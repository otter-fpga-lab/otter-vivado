"""跨线程 / 跨工程 Vivado 并发协调、工程级原子锁与准入裁决引擎。

核心原则：
1. 同工程写操作（同一规范化 .xpr / 工程目录）严禁并发，通过原子锁 + 活跃任务扫描拦截，
   并直接返回阻塞方的 job_id 与只读 watch_cmd 供调用方精准排队接力；
2. 不同工程 / 不同 worktree / 独立 OOC 综合 / 只读 .dcp 分析（如 report_power、
   report_qor_suggestions）只要主机物理内存与 Windows 虚拟提交余量健康，允许直接安全并行，
   并自动给出推荐的 -jobs 线程上限（防止盲目一刀切禁跑或盲目 8 核双开爆内存）。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from vivado_mcp.shared_registry import is_pid_alive

_RE_SET_VAR = re.compile(
    r"^\s*set\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*$",
    re.MULTILINE,
)
_RE_LASSIGN_ARGV = re.compile(
    r"^\s*lassign\s+\$argv\s+(.+?)\s*$",
    re.MULTILINE,
)
_RE_FILE_JOIN = re.compile(r"\[file\s+join\s+([^\[\]]+)\]")
_RE_FILE_NORMALIZE = re.compile(r"\[file\s+normalize\s+([^\[\]]+)\]")
_RE_OPEN_PROJECT = re.compile(
    r"\bopen_project\b([^\n;]*)",
    re.IGNORECASE,
)
_RE_CREATE_PROJECT = re.compile(
    r"\bcreate_project\b([^\n;]*)",
    re.IGNORECASE,
)
_RE_OPEN_CHECKPOINT = re.compile(
    r"\b(?:open_checkpoint|read_checkpoint)\b([^\n;]*)",
    re.IGNORECASE,
)
_RE_OOC_SYNTH = re.compile(
    r"\bsynth_design\b[^\n;]*-mode\s+out_of_context\b",
    re.IGNORECASE,
)
_RE_WRITE_CMDS = re.compile(
    r"\b(?:"
    r"launch_runs|reset_run|create_project|save_bd_design|generate_target|"
    r"upgrade_ip|add_files|remove_files|import_files|write_bitstream|"
    r"write_device_image|write_hw_platform|opt_design|place_design|route_design"
    r")\b",
    re.IGNORECASE,
)
_RE_XPR_TOKEN = re.compile(r'["{]?([^"\'{}\s;]+\.xpr)["}]?', re.IGNORECASE)
_RE_DCP_TOKEN = re.compile(r'["{]?([^"\'{}\s;]+\.dcp)["}]?', re.IGNORECASE)
_RE_RUNS_DIR = re.compile(r'["{]?([^"\'{}\s;]+?\.runs)(?:[/\\][^"\'{}\s;]*)?["}]?', re.IGNORECASE)


def norm_project_key(path: str | Path | None) -> str:
    """将工程目录或 .xpr/.runs 路径规范化为跨进程可比的唯一键（Windows 大小写无关）。"""
    raw = str(path or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    p = Path(raw)
    low_name = p.name.lower()
    if low_name.endswith(".xpr") or low_name.endswith(".runs"):
        p = p.parent
    elif low_name in {"synth_1", "impl_1"} and p.parent.name.lower().endswith(".runs"):
        p = p.parent.parent
    try:
        resolved = p.expanduser().resolve(strict=False)
    except OSError:
        resolved = p
    return os.path.normcase(str(resolved).rstrip("\\/"))


_RE_FLOW_LAUNCH = re.compile(r"\blaunch_runs\b([^\n;]*)", re.IGNORECASE)
_RE_FLOW_RESET_SYNTH = re.compile(r"\breset_runs?\b[^\n;]*\bsynth_\w*", re.IGNORECASE)
_RE_FLOW_SYNTH_DESIGN = re.compile(r"\bsynth_design\b([^\n;]*)", re.IGNORECASE)
_RE_FLOW_IMPL_CMDS = re.compile(r"\b(?:place_design|route_design)\b", re.IGNORECASE)


def classify_tcl_flow(text: str) -> str:
    """粗分类批处理 Tcl 的构建流程，用于 watch 历史耗时只比较同类作业。

    返回 ``full``（综合+实现）、``impl``（仅实现，如只改 XDC）、``synth``、``elab``
    （``synth_design -rtl``）、``ooc`` 或 ``other``。
    """
    body = _strip_tcl_comments(str(text or "").replace("\\\r\n", " ").replace("\\\n", " "))
    if not body.strip():
        return "other"
    has_impl = bool(_RE_FLOW_IMPL_CMDS.search(body))
    has_synth = bool(_RE_FLOW_RESET_SYNTH.search(body))
    for m in _RE_FLOW_LAUNCH.finditer(body):
        args = m.group(1).lower()
        if re.search(r"\bimpl_\w*", args) or "write_bitstream" in args:
            has_impl = True
        if re.search(r"\bsynth_\w*", args):
            has_synth = True
    has_elab = False
    for m in _RE_FLOW_SYNTH_DESIGN.finditer(body):
        args = m.group(1).lower()
        if "-rtl" in args:
            has_elab = True
        elif "out_of_context" in args and not has_impl:
            return "ooc"
        else:
            has_synth = True
    if has_impl:
        return "full" if has_synth else "impl"
    if has_synth:
        return "synth"
    return "elab" if has_elab else "other"


def short_project_path(path: str | Path | None) -> str:
    """缩短工程路径展示，保留 worktree/仓名 与工程目录名以便区分同名工程不同分支。"""
    raw = str(path or "").strip()
    if not raw:
        return ""
    parts = [seg for seg in raw.replace("\\", "/").split("/") if seg]
    if len(parts) <= 3:
        return "/".join(parts)
    # 保留 repo/worktree 标识 + 末级工程名（如 23_KY_26_OE02_17_7ev_io/.../PRJ_GMAX3405_XCZU7EV）
    if len(parts) >= 4 and parts[-2].lower() in {"04_project", "project", "projects", "vivado"}:
        return f"{parts[-3]}/.../{parts[-1]}"
    return f"{parts[-3]}/{parts[-2]}/{parts[-1]}"


def _strip_tcl_comments(text: str) -> str:
    cleaned: list[str] = []
    for line in text.splitlines():
        s = line.lstrip()
        if not s or s.startswith("#"):
            continue
        cleaned.append(line)
    return "\n".join(cleaned)


def _unquote_tcl_atom(token: str) -> str:
    t = token.strip()
    if len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or (t[0] == "{" and t[-1] == "}")):
        return t[1:-1].strip()
    return t


def _split_tcl_words(expr: str) -> list[str]:
    words: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    brace_depth = 0
    for ch in expr:
        if quote:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
            continue
        if brace_depth > 0:
            if ch == "{":
                brace_depth += 1
                cur.append(ch)
            elif ch == "}":
                brace_depth -= 1
                if brace_depth > 0:
                    cur.append(ch)
            else:
                cur.append(ch)
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "{":
            brace_depth = 1
        elif ch.isspace():
            if cur:
                words.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        words.append("".join(cur))
    return words


def _expand_vars(expr: str, env: dict[str, str]) -> str:
    def _sub(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        return env.get(name, m.group(0))

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", _sub, expr)


def _eval_simple_tcl_expr(raw: str, env: dict[str, str]) -> str:
    expr = raw.strip()
    for _ in range(4):
        prev = expr
        expr = _expand_vars(expr, env)

        def _join_rep(m: re.Match[str]) -> str:
            parts = [_unquote_tcl_atom(w) for w in _split_tcl_words(m.group(1))]
            parts = [p for p in parts if p]
            if not parts:
                return ""
            return str(Path(*parts))

        expr = _RE_FILE_JOIN.sub(_join_rep, expr)
        expr = _RE_FILE_NORMALIZE.sub(lambda m: _unquote_tcl_atom(m.group(1)), expr)
        if expr == prev:
            break
    return _unquote_tcl_atom(expr)


def _collect_simple_tcl_vars(body: str, tcl_args: Sequence[str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    args_list = [str(a) for a in (tcl_args or [])]
    for m in _RE_LASSIGN_ARGV.finditer(body):
        names = [w for w in _split_tcl_words(m.group(1)) if re.fullmatch(r"[A-Za-z_]\w*", w)]
        for idx, name in enumerate(names):
            if idx < len(args_list):
                env[name] = args_list[idx]
    for m in _RE_SET_VAR.finditer(body):
        name = m.group(1)
        rhs = m.group(2).strip()
        if rhs.startswith("[lindex") and "$argv" in rhs:
            m_idx = re.search(r"\b(\d+)\s*\]", rhs)
            if m_idx and int(m_idx.group(1)) < len(args_list):
                env[name] = args_list[int(m_idx.group(1))]
                continue
        if any(bad in rhs for bad in ("get_property", "get_runs", "get_files", "exec ")):
            continue
        val = _eval_simple_tcl_expr(rhs, env)
        if val and "$" not in val and "[" not in val:
            env[name] = val
    return env


def _resolve_candidate_path(raw: str, cwd: Path | None) -> Path | None:
    cleaned = _unquote_tcl_atom(raw)
    if not cleaned or "$" in cleaned or "[" in cleaned:
        return None
    p = Path(cleaned)
    if not p.is_absolute() and cwd is not None:
        p = cwd / p
    try:
        return p.expanduser().resolve(strict=False)
    except OSError:
        return p


def extract_tcl_project_access(
    tcl_text: str = "",
    *,
    tcl_path: str | Path | None = None,
    cwd: str | Path | None = None,
    tcl_args: Sequence[str] | None = None,
    kind: str = "batch_tcl",
) -> dict[str, str]:
    """静态分析批处理 Tcl 脚本的目标工程目录与读写访问模式。"""
    if kind == "ooc_synth":
        return {
            "access_mode": "ooc_isolated",
            "xpr_path": "",
            "project_root": "",
            "project_name": "",
            "dcp_path": "",
        }

    text = tcl_text or ""
    if not text and tcl_path:
        with contextlib.suppress(OSError):
            p = Path(tcl_path)
            if p.is_file():
                text = p.read_text(encoding="utf-8-sig", errors="replace")[:131072]

    cwd_path = Path(cwd).expanduser() if cwd else None
    if not text.strip():
        return {
            "access_mode": "project_write",
            "xpr_path": "",
            "project_root": "",
            "project_name": "",
            "dcp_path": "",
        }

    body = _strip_tcl_comments(text)
    env = _collect_simple_tcl_vars(body, tcl_args=tcl_args)

    xpr_resolved: Path | None = None
    proj_root: Path | None = None
    dcp_resolved: Path | None = None
    has_open_proj = False
    open_proj_readonly = False
    has_create_proj = False
    has_open_dcp = False

    for m in _RE_OPEN_PROJECT.finditer(body):
        has_open_proj = True
        arg_str = m.group(1)
        if "-read_only" in arg_str.lower():
            open_proj_readonly = True
        expanded = _eval_simple_tcl_expr(arg_str, env)
        words = [w for w in _split_tcl_words(expanded) if not w.startswith("-")]
        for w in words:
            if w.lower().endswith(".xpr"):
                cand = _resolve_candidate_path(w, cwd_path)
                if cand is not None:
                    xpr_resolved = cand
                    proj_root = cand.parent
                    break
        if xpr_resolved is None:
            mx = _RE_XPR_TOKEN.search(expanded)
            if mx:
                cand = _resolve_candidate_path(mx.group(1), cwd_path)
                if cand is not None:
                    xpr_resolved = cand
                    proj_root = cand.parent

    if proj_root is None:
        for m in _RE_CREATE_PROJECT.finditer(body):
            has_create_proj = True
            expanded = _eval_simple_tcl_expr(m.group(1), env)
            pos_words: list[str] = []
            raw_words = _split_tcl_words(expanded)
            skip_next = False
            for w in raw_words:
                if skip_next:
                    skip_next = False
                    continue
                if w.lower() in {"-part", "-board_part"}:
                    skip_next = True
                    continue
                if w.startswith("-"):
                    continue
                pos_words.append(w)
            if len(pos_words) >= 2:
                cand_dir = _resolve_candidate_path(pos_words[1], cwd_path)
                if cand_dir is not None:
                    proj_root = cand_dir
                    xpr_resolved = cand_dir / f"{pos_words[0]}.xpr"
                    break

    for m in _RE_OPEN_CHECKPOINT.finditer(body):
        has_open_dcp = True
        expanded = _eval_simple_tcl_expr(m.group(1), env)
        md = _RE_DCP_TOKEN.search(expanded)
        if md:
            dcp_resolved = _resolve_candidate_path(md.group(1), cwd_path)

    if proj_root is None and not has_open_dcp:
        mx = _RE_XPR_TOKEN.search(_eval_simple_tcl_expr(body, env))
        if mx:
            cand = _resolve_candidate_path(mx.group(1), cwd_path)
            if cand is not None:
                xpr_resolved = cand
                proj_root = cand.parent

    has_write = bool(_RE_WRITE_CMDS.search(body)) or has_create_proj
    has_ooc = bool(_RE_OOC_SYNTH.search(body))

    if has_open_dcp and not has_open_proj and not has_create_proj and not has_write:
        access_mode = "checkpoint_read"
    elif has_ooc and not has_open_proj and not has_create_proj:
        access_mode = "ooc_isolated"
    elif has_open_proj and open_proj_readonly and not has_write:
        access_mode = "project_read"
    elif has_open_proj and not has_write:
        access_mode = "project_read"
    else:
        access_mode = "project_write"

    proj_name = (
        xpr_resolved.stem
        if xpr_resolved is not None
        else (proj_root.name if proj_root is not None else "")
    )
    return {
        "access_mode": access_mode,
        "xpr_path": str(xpr_resolved) if xpr_resolved is not None else "",
        "project_root": str(proj_root) if proj_root is not None else "",
        "project_name": proj_name,
        "dcp_path": str(dcp_resolved) if dcp_resolved is not None else "",
    }


# ---------------------------------------------------------------------------
# Per-project atomic lock files (cross-process safe, auto-evicts dead PIDs)
# ---------------------------------------------------------------------------


def _default_locks_root(jobs_dir: Path | None = None) -> Path:
    if jobs_dir is not None:
        return Path(jobs_dir).expanduser().resolve(strict=False).parent / "locks"
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "otter-vivado" / "locks"
    return Path.home() / ".otter-vivado" / "locks"


def _project_lock_filename(project_root: str | Path) -> str:
    key = norm_project_key(project_root)
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return f"proj_{digest}.json"


def _read_lock_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _is_lock_record_alive(rec: dict[str, Any]) -> bool:
    pid = rec.get("pid")
    if isinstance(pid, int) and pid > 0:
        return is_pid_alive(pid)
    owner_pid = rec.get("owner_pid")
    if isinstance(owner_pid, int) and owner_pid > 0:
        return is_pid_alive(owner_pid)
    return False


def _atomic_write_lock(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".vlock-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()


def try_acquire_project_lock(
    project_root: str | Path,
    *,
    job_id: str,
    client: str = "",
    xpr_path: str = "",
    goal: str = "",
    pid: int | None = None,
    owner_pid: int | None = None,
    jobs_dir: Path | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """非阻塞原子获取单工程写锁；若旧锁持有进程已退出则自动清理回收。"""
    key = norm_project_key(project_root)
    if not key:
        return True, None
    root = _default_locks_root(jobs_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = root / _project_lock_filename(project_root)
    proj_path = Path(str(project_root)).expanduser().resolve(strict=False)
    record: dict[str, Any] = {
        "project_root": str(proj_path),
        "project_name": Path(xpr_path).stem if xpr_path else proj_path.name,
        "xpr_path": str(xpr_path or ""),
        "job_id": job_id,
        "client": client or "MCP",
        "goal": str(goal or "")[:160],
        "owner_pid": os.getpid() if owner_pid is None else owner_pid,
        "pid": pid,
        "acquired_at": time.time(),
    }
    payload = json.dumps(record, ensure_ascii=False).encode("utf-8")
    for _ in range(3):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            return True, record
        except FileExistsError:
            existing = _read_lock_file(path)
            if existing is None or not _is_lock_record_alive(existing):
                with contextlib.suppress(OSError):
                    path.unlink()
                continue
            if existing.get("job_id") == job_id:
                return True, existing
            return False, existing
    return False, _read_lock_file(path)


def update_project_lock_pid(
    project_root: str | Path,
    *,
    job_id: str,
    pid: int | None,
    jobs_dir: Path | None = None,
) -> None:
    if not norm_project_key(project_root):
        return
    path = _default_locks_root(jobs_dir) / _project_lock_filename(project_root)
    existing = _read_lock_file(path)
    if existing and existing.get("job_id") == job_id:
        existing["pid"] = pid
        existing["updated_at"] = time.time()
        with contextlib.suppress(OSError):
            _atomic_write_lock(path, existing)


def release_project_lock(
    project_root: str | Path,
    *,
    job_id: str,
    jobs_dir: Path | None = None,
) -> None:
    if not norm_project_key(project_root):
        return
    path = _default_locks_root(jobs_dir) / _project_lock_filename(project_root)
    existing = _read_lock_file(path)
    if existing and existing.get("job_id") == job_id:
        with contextlib.suppress(OSError):
            path.unlink()


def list_active_project_locks(jobs_dir: Path | None = None) -> list[dict[str, Any]]:
    """列出全部存活的工程写锁（不删除文件，纯只读）。"""
    root = _default_locks_root(jobs_dir)
    if not root.is_dir():
        return []
    active: list[dict[str, Any]] = []
    for item in sorted(root.glob("proj_*.json")):
        rec = _read_lock_file(item)
        if rec is None:
            continue
        if _is_lock_record_alive(rec):
            active.append(rec)
    return active


# ---------------------------------------------------------------------------
# Unified active-build inventory + concurrency admission evaluator
# ---------------------------------------------------------------------------


def _watch_cmd_for_job(job_id: str) -> str:
    if not job_id:
        return ""
    py = sys.executable or "python"
    py_q = f'"{py}"' if " " in py else py
    return f"{py_q} -B -m vivado_mcp watch --job {job_id}"


def collect_active_vivado_builds(
    *,
    batch_jobs: Sequence[dict[str, Any]] | None = None,
    remote_runs: Sequence[dict[str, Any]] | None = None,
    sessions: Sequence[dict[str, Any]] | None = None,
    telemetry: dict[str, Any] | None = None,
    jobs_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """汇总本机跨线程/跨 worktree 正在运行的 Vivado 任务并按工程/父进程去重。"""
    entries: list[dict[str, Any]] = []
    seen_job_ids: set[str] = set()
    seen_pids: set[int] = set()
    seen_proj_keys: set[str] = set()

    # Map PID -> RSS MB from telemetry (summing parent + child Vivado RSS when matched)
    eda_procs = list((telemetry or {}).get("eda_processes") or [])
    rss_by_pid: dict[int, float] = {}
    vivado_pids: set[int] = set()
    parent_by_pid: dict[int, int] = {}
    for p in eda_procs:
        if not isinstance(p, dict):
            continue
        pid = p.get("pid")
        if isinstance(pid, int) and pid > 0:
            rss_by_pid[pid] = float(p.get("rss_mb") or 0.0)
            ppid = p.get("parent_pid")
            if isinstance(ppid, int) and ppid > 0:
                parent_by_pid[pid] = ppid
            if str(p.get("name") or "").lower() in {"vivado.exe", "vivado"}:
                vivado_pids.add(pid)

    def _is_child_vivado(pid: int) -> bool:
        cur = parent_by_pid.get(pid, 0)
        seen: set[int] = set()
        for _ in range(8):
            if cur <= 0 or cur in seen:
                break
            if cur in vivado_pids:
                return True
            seen.add(cur)
            cur = parent_by_pid.get(cur, 0)
        return False

    # 1. Running batch jobs (cross-process persisted jobs)
    for j in batch_jobs or []:
        if not isinstance(j, dict):
            continue
        if str(j.get("status") or "").lower() != "running":
            continue
        pid = j.get("pid")
        owner_pid = j.get("owner_pid")
        if isinstance(pid, int) and pid > 0:
            alive = is_pid_alive(pid)
        else:
            alive = isinstance(owner_pid, int) and owner_pid > 0 and is_pid_alive(owner_pid)
        if not alive:
            continue
        jid = str(j.get("job_id") or "")
        access = extract_tcl_project_access(
            tcl_path=j.get("tcl_path"),
            cwd=j.get("cwd"),
            tcl_args=j.get("tcl_args") if isinstance(j.get("tcl_args"), list) else None,
            kind=str(j.get("kind") or "batch_tcl"),
        )
        proj_root = access["project_root"]
        if not proj_root and j.get("xpr_path"):
            proj_root = str(Path(str(j["xpr_path"])).parent)
        elif not proj_root and j.get("runs_dir"):
            rd = Path(str(j["runs_dir"]))
            proj_root = str(rd.parent if rd.name.lower().endswith(".runs") else rd)
        proj_name = (
            access["project_name"]
            or str(j.get("project") or "")
            or str(j.get("top") or "")
            or (Path(proj_root).name if proj_root else jid)
        )
        ram_mb = rss_by_pid.get(pid, 0.0) if isinstance(pid, int) else 0.0
        entry = {
            "proj": proj_name,
            "project_root": proj_root,
            "path_short": short_project_path(proj_root) if proj_root else "",
            "mode": access["access_mode"],
            "client": str(j.get("client") or "MCP"),
            "pid": pid if isinstance(pid, int) else None,
            "job_id": jid,
            "phase": str(j.get("current_phase") or ""),
            "ram_gb": round(ram_mb / 1024.0, 2) if ram_mb > 0 else None,
            "goal": str(j.get("goal") or ""),
            "watch_cmd": _watch_cmd_for_job(jid),
        }
        entries.append(entry)
        if jid:
            seen_job_ids.add(jid)
        if isinstance(pid, int) and pid > 0:
            seen_pids.add(pid)
        pk = norm_project_key(proj_root)
        if pk:
            seen_proj_keys.add(pk)

    # 2. Active atomic project locks (catches freshly starting jobs across processes)
    for lk in list_active_project_locks(jobs_dir):
        jid = str(lk.get("job_id") or "")
        pk = norm_project_key(lk.get("project_root"))
        if (jid and jid in seen_job_ids) or (pk and pk in seen_proj_keys):
            continue
        pid = lk.get("pid")
        proj_root = str(lk.get("project_root") or "")
        entries.append(
            {
                "proj": str(lk.get("project_name") or Path(proj_root).name),
                "project_root": proj_root,
                "path_short": short_project_path(proj_root),
                "mode": "project_write",
                "client": str(lk.get("client") or "MCP"),
                "pid": pid if isinstance(pid, int) else None,
                "job_id": jid,
                "phase": "",
                "ram_gb": (
                    round(rss_by_pid[pid] / 1024.0, 2)
                    if isinstance(pid, int) and pid in rss_by_pid and rss_by_pid[pid] > 0
                    else None
                ),
                "goal": str(lk.get("goal") or ""),
                "watch_cmd": _watch_cmd_for_job(jid),
            }
        )
        if jid:
            seen_job_ids.add(jid)
        if isinstance(pid, int) and pid > 0:
            seen_pids.add(pid)
        if pk:
            seen_proj_keys.add(pk)

    # 3. Live remote runs / sessions actively running synth/impl
    for rr in remote_runs or []:
        if not isinstance(rr, dict) or not rr.get("alive"):
            continue
        if str(rr.get("status") or "").lower() != "running":
            continue
        vpid = rr.get("vivado_pid") or rr.get("pid")
        if isinstance(vpid, int) and vpid in seen_pids:
            continue
        proj_path = str(rr.get("project_path") or "")
        proj_root = str(Path(proj_path).parent) if proj_path.lower().endswith(".xpr") else proj_path
        pk = norm_project_key(proj_root)
        if pk and pk in seen_proj_keys:
            continue
        entries.append(
            {
                "proj": str(rr.get("project_name") or (Path(proj_root).name if proj_root else "")),
                "project_root": proj_root,
                "path_short": short_project_path(proj_root),
                "mode": "project_write",
                "client": str(rr.get("client") or "Session"),
                "pid": vpid if isinstance(vpid, int) else None,
                "job_id": "",
                "phase": str(rr.get("run_name") or ""),
                "ram_gb": (
                    round(rss_by_pid[vpid] / 1024.0, 2)
                    if isinstance(vpid, int) and vpid in rss_by_pid and rss_by_pid[vpid] > 0
                    else None
                ),
                "goal": "",
                "watch_cmd": "",
            }
        )
        if isinstance(vpid, int) and vpid > 0:
            seen_pids.add(vpid)
        if pk:
            seen_proj_keys.add(pk)

    # 4. External non-orphan, non-child vivado.exe processes (e.g. raw CLI / other worktree)
    for p in eda_procs:
        if not isinstance(p, dict):
            continue
        if str(p.get("name") or "").lower() not in {"vivado.exe", "vivado"}:
            continue
        pid = p.get("pid")
        if not isinstance(pid, int) or pid <= 0 or pid in seen_pids:
            continue
        if p.get("is_orphan"):
            continue
        if p.get("is_child_vivado") or _is_child_vivado(pid):
            continue
        xpr_p = str(p.get("xpr_path") or "")
        src_p = str(p.get("source_path") or "")
        log_p = str(p.get("log_path") or "")
        mode_raw = str(p.get("mode") or "").lower()
        access = (
            extract_tcl_project_access(tcl_path=src_p)
            if src_p and Path(src_p).is_file()
            else {"access_mode": "", "project_root": "", "project_name": ""}
        )
        proj_root = access["project_root"]
        if not proj_root and xpr_p:
            proj_root = str(Path(xpr_p).parent)
        elif not proj_root and (log_p or src_p):
            mr = _RE_RUNS_DIR.search(log_p or "") or _RE_RUNS_DIR.search(src_p or "")
            if mr:
                proj_root = str(Path(mr.group(1)).parent)
        pk = norm_project_key(proj_root)
        if pk and pk in seen_proj_keys:
            continue
        is_gui = mode_raw == "gui" or str(p.get("owner_client") or "") in {"GUI", "Vivado GUI"}
        eff_mode = (
            "gui_session"
            if is_gui
            else (access["access_mode"] or ("project_write" if proj_root else "external_batch"))
        )
        ram_mb = float(p.get("rss_mb") or 0.0)
        entries.append(
            {
                "proj": (
                    access["project_name"]
                    or str(p.get("project_hint") or "")
                    or str(p.get("associated_label") or "")
                    or f"PID {pid}"
                ),
                "project_root": proj_root,
                "path_short": short_project_path(proj_root) if proj_root else "",
                "mode": eff_mode,
                "client": str(p.get("owner_client") or "外部"),
                "pid": pid,
                "job_id": "",
                "phase": mode_raw or "running",
                "ram_gb": round(ram_mb / 1024.0, 2) if ram_mb > 0 else None,
                "goal": "",
                "watch_cmd": "",
            }
        )
        seen_pids.add(pid)
        if pk:
            seen_proj_keys.add(pk)

    return entries


def evaluate_vivado_admission(
    *,
    active_builds: Sequence[dict[str, Any]],
    ram_avail_gb: float | None = None,
    commit_avail_gb: float | None = None,
    cpu_count: int = 8,
    orphan_count: int = 0,
    target_project_root: str = "",
    access_mode: str = "project_write",
) -> dict[str, Any]:
    """给出明确、结构化的 Vivado 并发准入裁决与推荐 `-jobs` 线程数。"""
    active_list = [dict(b) for b in active_builds]
    # Heavy active builds exclude idle GUI sessions when computing parallel load
    busy_builds = [b for b in active_list if b.get("mode") != "gui_session"]
    target_key = norm_project_key(target_project_root)

    # 1. Same-project write conflict check (hard gate)
    if access_mode == "project_write" and target_key:
        for b in busy_builds:
            b_key = norm_project_key(b.get("project_root"))
            if b_key and b_key == target_key and b.get("mode") == "project_write":
                who = b.get("client") or "其他线程"
                holder = b.get("job_id") or (f"PID {b['pid']}" if b.get("pid") else "活跃任务")
                proj_disp = b.get("path_short") or b.get("proj") or target_project_root
                reason = (
                    f"同工程冲突：{who} ({holder}) 正在写入同一工程 {proj_disp}，"
                    "禁止同工程并发修改 .xpr/.runs。"
                )
                return {
                    "verdict": "conflict_same_project",
                    "can_start": False,
                    "recommended_jobs": 0,
                    "blocker": b,
                    "parallel_with": busy_builds,
                    "reason": reason,
                }

    # 2. Memory / Windows commit guard (only blocks when another Vivado is active & RAM tight)
    is_light = access_mode in {"checkpoint_read", "ooc_isolated", "project_read"}
    min_ram = 3.0 if is_light else 6.0
    min_commit = 3.5 if is_light else 6.0
    ram_tight = ram_avail_gb is not None and ram_avail_gb < min_ram
    commit_tight = commit_avail_gb is not None and commit_avail_gb < min_commit
    if busy_builds and (ram_tight or commit_tight):
        parts: list[str] = []
        if ram_avail_gb is not None:
            parts.append(f"物理剩余 {ram_avail_gb:.1f} GB")
        if commit_avail_gb is not None:
            parts.append(f"提交余量 {commit_avail_gb:.1f} GB")
        orphan_tip = f"（当前有 {orphan_count} 个残留进程可先一键清理）" if orphan_count > 0 else ""
        return {
            "verdict": "wait_memory_tight",
            "can_start": False,
            "recommended_jobs": 0,
            "blocker": busy_builds[0],
            "parallel_with": busy_builds,
            "reason": (
                f"主机内存偏紧（{', '.join(parts)}），且已有 {len(busy_builds)} 个活跃 Vivado，"
                f"暂缓双开以防 OOM 崩掉在跑任务{orphan_tip}。"
            ),
        }

    # 3. Compute safe recommended -jobs
    cores = max(2, int(cpu_count or 8))
    if access_mode == "checkpoint_read":
        rec_jobs = 1
    elif not busy_builds:
        rec_jobs = min(8, max(2, cores // 2))
        if (commit_avail_gb is not None and commit_avail_gb < 7.0) or (
            ram_avail_gb is not None and ram_avail_gb < 8.0
        ):
            rec_jobs = 2
        elif (commit_avail_gb is not None and commit_avail_gb < 12.0) or (
            ram_avail_gb is not None and ram_avail_gb < 14.0
        ):
            rec_jobs = min(rec_jobs, 4)
    else:
        plenty_mem = (ram_avail_gb is None or ram_avail_gb >= 20.0) and (
            commit_avail_gb is None or commit_avail_gb >= 16.0
        )
        if len(busy_builds) == 1 and plenty_mem:
            rec_jobs = min(4, max(2, cores // 4))
        else:
            rec_jobs = 2

    if not busy_builds:
        return {
            "verdict": "idle_clear",
            "can_start": True,
            "recommended_jobs": rec_jobs,
            "blocker": None,
            "parallel_with": [],
            "reason": f"本机无其他活跃 Vivado 构建，可直接启动（建议 -jobs {rec_jobs}）。",
        }

    other_desc = ", ".join(
        f"{b.get('proj') or 'Vivado'}({b.get('client') or '外部'})" for b in busy_builds[:3]
    )
    verdict = "safe_parallel" if target_project_root or is_light else "parallel_ok_other_projects"
    return {
        "verdict": verdict,
        "can_start": True,
        "recommended_jobs": rec_jobs,
        "blocker": None,
        "parallel_with": busy_builds,
        "reason": (
            f"不同工程/只读任务可安全并行（正在运行：{other_desc}），"
            f"无需死等；建议 -jobs {rec_jobs}。"
        ),
    }

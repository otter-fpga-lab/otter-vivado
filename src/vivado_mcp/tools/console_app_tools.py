"""Antigravity / 浏览器 Vivado 控制台 MCP App 服务端资源、入口与零 Token 工具。"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from mcp.server.mcpserver import Context
from mcp.types import CallToolResult, TextContent

from vivado_mcp.analysis.util_parser import (
    is_hierarchical_utilization_text,
    parse_hierarchical_utilization,
)
from vivado_mcp.analysis.xpr_parser import parse_xpr
from vivado_mcp.batch_jobs import (
    _decode_utf8_or_fallback,
    _is_link_or_junction,
    backfill_violating_paths_for_item,
    classify_batch_job_role,
    collect_project_context,
    enrich_batch_job_from_runs,
    enrich_remote_run_from_runs,
    infer_toolchain_meta,
    parse_directory_reports,
)
from vivado_mcp.build_eta import compute_build_eta
from vivado_mcp.build_pipeline import compute_build_pipeline
from vivado_mcp.concurrency import (
    collect_active_vivado_builds,
    evaluate_vivado_admission,
)
from vivado_mcp.config import find_vivado, list_vivado_installations
from vivado_mcp.console_http import (
    ConsoleHttpServer,
    is_standalone_console_mode,
    open_console_app_window,
    preferred_console_port,
    probe_existing_console_hub,
    spawn_standalone_console_hub,
)
from vivado_mcp.mcp_proxy import (
    get_backend_reload_status,
    request_backend_reload,
    write_worker_proxy_state,
)
from vivado_mcp.remote_bridge import (
    build_console_remote_payload,
    fetch_remote_artifacts,
    probe_remote_host,
    read_remote_build_logs,
    refresh_remote_build,
    schedule_active_remote_polls,
    submit_remote_xpr_build,
    sync_host_remote_builds,
)

CONSOLE_APP_URI = "ui://otter-vivado/console.html"
BUILD_CARD_URI = "ui://otter-vivado/build-card.html"

from vivado_mcp.server import (  # noqa: E402
    AppContext,
    compute_worker_busy_state,
    get_app_context,
    mcp,
)
from vivado_mcp.shared_registry import detect_client_source, is_pid_alive  # noqa: E402
from vivado_mcp.system_telemetry import (  # noqa: E402
    collect_system_telemetry,
    get_host_commit_memory,
    infer_pids_clients,
    kill_eda_process,
)
from vivado_mcp.vivado.child_env import sanitize_vivado_child_env  # noqa: E402
from vivado_mcp.vivado.tcl_utils import to_tcl_path  # noqa: E402

logger = logging.getLogger(__name__)

_APP_HTML_ENV = "VIVADO_CONSOLE_APP_HTML"
_BUILD_CARD_HTML_ENV = "VIVADO_BUILD_CARD_HTML"
_MAX_STRUCTURED_BYTES = 240 * 1024
_MAX_REPORT_PREVIEW_BYTES = 4 * 1024 * 1024
_MAX_HIER_RPT_BYTES = 16 * 1024 * 1024
_MAX_REPORT_RESPONSE_BYTES = 240 * 1024
_ALLOWED_REPORT_EXTS = frozenset({".rpt", ".log", ".txt"})

_EXTERNAL_ROOTS_LOCK = threading.Lock()
_EXTERNAL_ALLOWED_ROOTS: list[Path] = []
_STATE_CACHE_LOCK = threading.Lock()
_INSTALLS_CACHE: tuple[float, tuple[str, str], dict[str, Any]] | None = None
_TELEMETRY_CACHE: tuple[float, tuple[Any, ...], dict[str, Any]] | None = None
_SESSIONS_CACHE: tuple[float, int, list[dict[str, Any]]] | None = None
_PROJECT_CTX_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
_ENRICH_ITEM_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_EXT_REPORT_CACHE: dict[str, tuple[float, tuple[int, int], dict[str, Any] | None]] = {}
_INSTALLS_TTL_SEC = 60.0
_TELEMETRY_TTL_SEC = 1.5
_SESSIONS_TTL_SEC = 3.0
_PROJECT_CTX_TTL_SEC = 5.0
_EXT_REPORT_TTL_SEC = 15.0
_ORIG_LIST_VIVADO_INSTALLATIONS = list_vivado_installations
_ORIG_COLLECT_SYSTEM_TELEMETRY = collect_system_telemetry
_ORIG_COLLECT_PROJECT_CONTEXT = collect_project_context
_ORIG_ENRICH_BATCH_JOB = enrich_batch_job_from_runs
_ORIG_ENRICH_REMOTE_RUN = enrich_remote_run_from_runs
_ORIG_COMPUTE_BUILD_ETA = compute_build_eta
_ORIG_COMPUTE_BUILD_PIPELINE = compute_build_pipeline
_ORIG_INFER_TOOLCHAIN_META = infer_toolchain_meta

_ENRICH_CACHED_FIELDS = (
    "runs_dir",
    "xpr_path",
    "project",
    "project_name",
    "part",
    "top",
    "vivado_version",
    "utilization",
    "utilization_source",
    "pblock_utilization",
    "pblock_utilization_source",
    "timing",
    "diagnostics",
    "reports",
    "eta",
    "pipeline",
    "job_role",
    "script_label",
    "tool_meta",
    "hier_utilization_report",
    "dcp_path",
    "build_elapsed_sec",
    "session_uptime_sec",
)


def invalidate_console_caches() -> None:
    """清空控制台短期聚合缓存（任务变更、提取模块资源或进程清理后立即生效）。"""
    global _TELEMETRY_CACHE, _SESSIONS_CACHE
    with _STATE_CACHE_LOCK:
        _TELEMETRY_CACHE = None
        _SESSIONS_CACHE = None
        _PROJECT_CTX_CACHE.clear()
        _ENRICH_ITEM_CACHE.clear()
        _EXT_REPORT_CACHE.clear()


def _cached_list_vivado_installations() -> dict[str, Any]:
    global _INSTALLS_CACHE
    if list_vivado_installations is not _ORIG_LIST_VIVADO_INSTALLATIONS:
        return list_vivado_installations()
    env_sig = (os.environ.get("VIVADO_PATH", ""), os.environ.get("PATH", ""))
    now = time.monotonic()
    with _STATE_CACHE_LOCK:
        if (
            _INSTALLS_CACHE is not None
            and _INSTALLS_CACHE[1] == env_sig
            and (now - _INSTALLS_CACHE[0]) < _INSTALLS_TTL_SEC
        ):
            return copy.deepcopy(_INSTALLS_CACHE[2])
    data = list_vivado_installations()
    with _STATE_CACHE_LOCK:
        _INSTALLS_CACHE = (time.monotonic(), env_sig, copy.deepcopy(data))
    return data


def _cached_collect_system_telemetry(
    known_pids: dict[int, dict[str, Any]], *, has_attached_gui: bool
) -> dict[str, Any]:
    global _TELEMETRY_CACHE
    if collect_system_telemetry is not _ORIG_COLLECT_SYSTEM_TELEMETRY:
        return collect_system_telemetry(known_pids, has_attached_gui=has_attached_gui)
    key = (
        tuple(
            sorted(
                (
                    int(pid),
                    str(info.get("owner_client") or ""),
                    bool(info.get("is_attached_gui")),
                    bool(info.get("owner_alive")),
                )
                for pid, info in known_pids.items()
            )
        ),
        bool(has_attached_gui),
    )
    now = time.monotonic()
    with _STATE_CACHE_LOCK:
        if (
            _TELEMETRY_CACHE is not None
            and _TELEMETRY_CACHE[1] == key
            and (now - _TELEMETRY_CACHE[0]) < _TELEMETRY_TTL_SEC
        ):
            return copy.deepcopy(_TELEMETRY_CACHE[2])
    data = collect_system_telemetry(known_pids, has_attached_gui=has_attached_gui)
    with _STATE_CACHE_LOCK:
        _TELEMETRY_CACHE = (time.monotonic(), key, copy.deepcopy(data))
    return data


def _quick_path_mtime_sig(path_str: str) -> int:
    if not path_str:
        return 0
    try:
        return int(Path(path_str).stat().st_mtime_ns)
    except OSError:
        return 0


def _quick_runs_sig(
    xpr_path: str, runs_dir: str, output_dir: str, memo: dict[str, tuple[int, ...]]
) -> tuple[int, ...]:
    key = f"{xpr_path}|{runs_dir}|{output_dir}"
    if key in memo:
        return memo[key]
    rd = runs_dir
    if not rd and xpr_path:
        xp = Path(xpr_path)
        cand = xp.parent / f"{xp.stem}.runs"
        if cand.is_dir():
            rd = str(cand)
    sig_parts: list[int] = [_quick_path_mtime_sig(xpr_path), _quick_path_mtime_sig(output_dir)]
    if rd:
        rd_p = Path(rd)
        if rd_p.name.lower() in {"impl_1", "synth_1"} and rd_p.parent.name.lower().endswith(
            ".runs"
        ):
            rd_p = rd_p.parent
        sig_parts.append(_quick_path_mtime_sig(str(rd_p)))
        for sub in ("impl_1", "synth_1"):
            sp = rd_p / sub
            sig_parts.append(_quick_path_mtime_sig(str(sp)))
            sig_parts.append(_quick_path_mtime_sig(str(sp / "runme.log")))
            sig_parts.append(_quick_path_mtime_sig(str(sp / ".vivado.end.rst")))
    res = tuple(sig_parts)
    memo[key] = res
    return res
_RE_EXT_PHASE = re.compile(
    r"^\s*(Phase\s+\d+(?:\.\d+)?\b[^|\r\n]*|Start(?:ing)?\s+[^:\r\n]+|"
    r"Command:\s+\S+|INFO:\s*\[(?:Synth|Opt|Place|Route|Vivado)\b[^\]\r\n]*\][^\r\n]{0,80})",
    re.IGNORECASE,
)
_RE_EXT_TOP_TCL = re.compile(r"synth_design[^\r\n]*?-top\s+([A-Za-z0-9_.\-]+)")
_RE_EXT_PART_TCL = re.compile(r"synth_design[^\r\n]*?-part\s+([A-Za-z0-9_.\-]+)")


def _hier_cache_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "otter-vivado" / "hier_cache"


def _hier_cache_path_for_dcp(dcp_path: Path) -> Path:
    st = dcp_path.stat()
    key = f"{os.path.normcase(str(dcp_path.resolve()))}|{st.st_mtime_ns}|{st.st_size}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return _hier_cache_dir() / f"hier_{digest}.rpt"


def _get_external_allowed_roots() -> list[Path]:
    with _EXTERNAL_ROOTS_LOCK:
        return list(_EXTERNAL_ALLOWED_ROOTS)


def _set_external_allowed_roots(roots: list[Path]) -> None:
    cleaned: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        if _is_link_or_junction(r) or not r.is_dir():
            continue
        try:
            res = r.resolve(strict=True)
        except OSError:
            continue
        if _is_link_or_junction(res) or not res.is_dir():
            continue
        k = os.path.normcase(str(res))
        if k not in seen:
            seen.add(k)
            cleaned.append(res)
    with _EXTERNAL_ROOTS_LOCK:
        _EXTERNAL_ALLOWED_ROOTS[:] = cleaned[:24]


def _find_best_dcp_for_dirs(search_dirs: list[Path]) -> str:
    """在候选目录中只读定位最佳 .dcp（优先 routed > placed > impl > synth）。"""
    best: tuple[int, float, Path] | None = None
    seen: set[str] = set()
    for base in search_dirs:
        if not base.is_dir() or _is_link_or_junction(base):
            continue
        try:
            entries = list(base.iterdir())
        except OSError:
            continue
        for item in entries:
            if not item.is_file() or _is_link_or_junction(item):
                continue
            if item.suffix.lower() != ".dcp":
                continue
            norm = os.path.normcase(str(item))
            if norm in seen:
                continue
            seen.add(norm)
            nm = item.name.lower()
            if "routed" in nm:
                prio = 5
            elif "postroute" in nm or "physopt" in nm:
                prio = 4
            elif "placed" in nm:
                prio = 3
            elif "opt" in nm:
                prio = 2
            else:
                prio = 1
            if "impl" in base.name.lower():
                prio += 2
            try:
                mt = item.stat().st_mtime
            except OSError:
                mt = 0.0
            cand = (prio, mt, item)
            if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                best = cand
    return str(best[2].resolve()) if best is not None else ""


def _enrich_hier_and_dcp_for_item(item: dict[str, Any]) -> None:
    """为构建/工程条目补充轻量 hier_utilization_report 与 dcp_path（不塞大树进主状态）。"""
    if not isinstance(item, dict):
        return
    candidate_dirs: list[Path] = []
    runs_raw = str(item.get("runs_dir") or "").strip()
    run_raw = str(item.get("run_dir") or "").strip()
    out_raw = str(item.get("output_dir") or "").strip()
    xpr_raw = str(item.get("xpr_path") or "").strip()

    if runs_raw:
        rd = Path(runs_raw)
        if rd.is_dir():
            candidate_dirs.extend([rd / "impl_1", rd / "synth_1", rd])
    elif xpr_raw:
        xp = Path(xpr_raw)
        rd = xp.parent / f"{xp.stem}.runs"
        if rd.is_dir():
            candidate_dirs.extend([rd / "impl_1", rd / "synth_1", rd])
    if run_raw:
        candidate_dirs.append(Path(run_raw))
    if out_raw:
        od = Path(out_raw)
        candidate_dirs.append(od)
        if (od / "r").is_dir():
            candidate_dirs.append(od / "r")
        if od.name.lower().endswith(".runs"):
            candidate_dirs.extend([od / "impl_1", od / "synth_1"])

    dcp_path = str(item.get("dcp_path") or "").strip()
    if not dcp_path or not Path(dcp_path).is_file():
        dcp_path = _find_best_dcp_for_dirs(candidate_dirs)
    if dcp_path:
        item["dcp_path"] = dcp_path

    hier_rpt = str(item.get("hier_utilization_report") or "").strip()
    if hier_rpt and not Path(hier_rpt).is_file():
        hier_rpt = ""

    if not hier_rpt:
        # 1. 检查已登记的报告列表（u.rpt / *hier*.rpt）
        for rep in item.get("reports") or []:
            if not isinstance(rep, dict):
                continue
            rp = str(rep.get("path") or "").strip()
            rn = str(rep.get("name") or "").lower()
            if not rp or not rn.endswith(".rpt"):
                continue
            if "hier" not in rn and rn != "u.rpt":
                continue
            p = Path(rp)
            if p.is_file() and not _is_link_or_junction(p):
                with contextlib.suppress(OSError):
                    head = p.read_bytes()[:16384].decode("utf-8-sig", errors="replace")
                    if is_hierarchical_utilization_text(head):
                        hier_rpt = str(p.resolve())
                        break

    if not hier_rpt:
        # 2. 检查候选目录中的标准文件名
        for d in candidate_dirs:
            if not d.is_dir() or _is_link_or_junction(d):
                continue
            for fname in ("utilization_hier.rpt", "u.rpt"):
                cand = d / fname
                if cand.is_file() and not _is_link_or_junction(cand):
                    with contextlib.suppress(OSError):
                        head = cand.read_bytes()[:16384].decode("utf-8-sig", errors="replace")
                        if is_hierarchical_utilization_text(head):
                            hier_rpt = str(cand.resolve())
                            break
            if hier_rpt:
                break

    if not hier_rpt and dcp_path:
        # 3. 检查本机 DCP 层级缓存
        with contextlib.suppress(OSError):
            cached = _hier_cache_path_for_dcp(Path(dcp_path))
            if cached.is_file() and cached.stat().st_size > 0:
                hier_rpt = str(cached.resolve())

    if hier_rpt:
        item["hier_utilization_report"] = hier_rpt


def _synthesize_external_vivado_jobs(
    system: dict[str, Any],
    existing_batch_jobs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[Path]]:
    """将命令行直启的活跃外部 Vivado 编译进程合成为控制台「运行中」条目。"""
    running_pids: set[int] = set()
    for j in existing_batch_jobs:
        if isinstance(j, dict) and str(j.get("status") or "").lower() == "running":
            p = j.get("pid")
            if isinstance(p, int) and p > 0:
                running_pids.add(p)

    synthesized: list[dict[str, Any]] = []
    ext_roots: list[Path] = []
    now = time.time()

    for proc in system.get("eda_processes") or []:
        if not isinstance(proc, dict) or not proc.get("external_active"):
            continue
        if proc.get("is_child_vivado"):
            continue
        pid = int(proc.get("pid") or 0)
        if pid <= 0 or pid in running_pids:
            continue

        log_str = str(proc.get("log_path") or "").strip()
        src_str = str(proc.get("source_path") or "").strip()
        xpr_str = str(proc.get("xpr_path") or "").strip()
        log_p = Path(log_str) if log_str else None
        src_p = Path(src_str) if src_str else None
        xpr_p = Path(xpr_str) if xpr_str else None

        out_dir: Path | None = None
        if log_p is not None and log_p.parent.is_dir():
            out_dir = log_p.parent
        elif src_p is not None and src_p.parent.is_dir():
            out_dir = src_p.parent
        elif xpr_p is not None and xpr_p.parent.is_dir():
            out_dir = xpr_p.parent

        if out_dir is not None:
            ext_roots.append(out_dir)
        if src_p is not None and src_p.parent.is_dir():
            ext_roots.append(src_p.parent)

        hint_blob = f"{src_str} {log_str} {out_dir or ''}".lower()
        is_ooc = ("ooc" in hint_blob) and not xpr_str

        # 快速从 Tcl 脚本首部与日志尾部提取 Top/Part/阶段/尾行
        top = ""
        part = ""
        if src_p is not None and src_p.is_file() and not _is_link_or_junction(src_p):
            with contextlib.suppress(OSError):
                head_tcl = src_p.read_bytes()[:8192].decode("utf-8-sig", errors="replace")
                m_top = _RE_EXT_TOP_TCL.search(head_tcl)
                m_part = _RE_EXT_PART_TCL.search(head_tcl)
                if m_top:
                    top = m_top.group(1)
                if m_part:
                    part = m_part.group(1)

        log_tail: list[dict[str, Any]] = []
        phases: list[dict[str, Any]] = []
        current_phase = ""
        if log_p is not None and log_p.is_file() and not _is_link_or_junction(log_p):
            with contextlib.suppress(OSError):
                sz = log_p.stat().st_size
                with log_p.open("rb") as fh:
                    if sz > 32768:
                        fh.seek(sz - 32768)
                    raw = fh.read(32768)
                text = _decode_utf8_or_fallback(
                    raw, offset_nonzero=(sz > 32768), final=(sz <= 32768)
                )
                lines = text.splitlines()
                if sz > 32768 and lines:
                    lines = lines[1:]
                for idx, ln in enumerate(lines[-30:], 1):
                    log_tail.append({"line": idx, "text": ln[:300]})
                for idx, ln in enumerate(lines, 1):
                    s = ln.strip()
                    m_ph = _RE_EXT_PHASE.match(s)
                    if m_ph:
                        phases.append({"line": idx, "text": m_ph.group(1).strip()[:100]})
                if phases:
                    current_phase = phases[-1]["text"]

        parsed_reports: dict[str, Any] | None = None
        if out_dir is not None:
            eff_log = log_p if (log_p is not None and log_p.is_file()) else None
            ext_key = f"{out_dir}|{eff_log or ''}"
            ext_sig = (
                _quick_path_mtime_sig(str(out_dir)),
                _quick_path_mtime_sig(str(eff_log)) if eff_log else 0,
            )
            now_m = time.monotonic()
            cached_hit = False
            with _STATE_CACHE_LOCK:
                c_entry = _EXT_REPORT_CACHE.get(ext_key)
                if (
                    c_entry is not None
                    and c_entry[1] == ext_sig
                    and (now_m - c_entry[0]) < _EXT_REPORT_TTL_SEC
                ):
                    parsed_reports = copy.deepcopy(c_entry[2])
                    cached_hit = True
            if not cached_hit:
                with contextlib.suppress(Exception):
                    parsed_reports = parse_directory_reports(
                        out_dir,
                        log_path=eff_log,
                        is_failed=False,
                        scan_nonstandard=False,
                        max_issues=12,
                        log_tail_lines=25,
                        max_log_bytes=256 * 1024,
                        skip_other_logs=True,
                    )
                with _STATE_CACHE_LOCK:
                    if len(_EXT_REPORT_CACHE) > 32:
                        _EXT_REPORT_CACHE.clear()
                    _EXT_REPORT_CACHE[ext_key] = (
                        time.monotonic(),
                        ext_sig,
                        copy.deepcopy(parsed_reports),
                    )

        if parsed_reports is not None:
            top = top or str(parsed_reports.get("inferred_top") or "")
            part = part or str(parsed_reports.get("inferred_part") or "")
            if parsed_reports.get("phases"):
                phases = list(parsed_reports["phases"])[-16:]
                current_phase = str(parsed_reports.get("current_phase") or current_phase)
            if parsed_reports.get("log_tail"):
                log_tail = list(parsed_reports["log_tail"])[-25:]

        uptime = float(proc.get("uptime_sec") or 0.0)
        proj_name = (
            xpr_p.stem
            if xpr_p is not None
            else (out_dir.name if out_dir is not None else f"vivado-{pid}")
        )
        ver = str(proc.get("vivado_version") or "") or str(
            (parsed_reports or {}).get("inferred_version") or ""
        )
        job_entry: dict[str, Any] = {
            "job_id": f"ext_pid_{pid}",
            "kind": "ooc_synth" if is_ooc else "batch_tcl",
            "status": "running",
            "external": True,
            "pid": pid,
            "rss_mb": proc.get("rss_mb"),
            "started_at": max(0.0, now - uptime),
            "finished_at": None,
            "elapsed_sec": round(uptime, 1),
            "exit_code": None,
            "top": top or (out_dir.name if is_ooc and out_dir else ""),
            "part": part,
            "project": proj_name,
            "xpr_path": str(xpr_p) if xpr_p is not None else "",
            "tcl_path": str(src_p) if src_p is not None else "",
            "output_dir": str(out_dir) if out_dir is not None else "",
            "log_path": str(log_p) if log_p is not None else "",
            "vivado_version": ver,
            "current_phase": current_phase or "外部 Vivado 批处理运行中",
            "phases": phases[-16:],
            "timing": (parsed_reports or {}).get("timing")
            or {"wns": None, "tns": None, "whs": None, "ths": None, "parse_status": "missing"},
            "utilization": (parsed_reports or {}).get("utilization")
            or {"lut": None, "ff": None, "bram": None, "dsp": None},
            "utilization_source": str((parsed_reports or {}).get("utilization_source") or ""),
            "hier_utilization_report": str(
                (parsed_reports or {}).get("hier_utilization_report") or ""
            ),
            "diagnostics": (parsed_reports or {}).get("diagnostics")
            or {"errors": 0, "critical_warnings": 0, "warnings": 0, "top_issues": []},
            "reports": (parsed_reports or {}).get("reports") or [],
            "log_tail": log_tail,
            "client": str(proc.get("owner_client") or "外部"),
            "owner_pid": proc.get("owner_pid"),
            "is_local_owner": False,
        }
        synthesized.append(job_entry)

    return synthesized, ext_roots


def read_console_html() -> str:
    """读取单文件控制台 HTML；支持 VIVADO_CONSOLE_APP_HTML 环境变量热覆盖。"""
    override = os.environ.get(_APP_HTML_ENV, "").strip()
    if override:
        path = Path(override).expanduser().resolve(strict=True)
        if not path.is_file():
            raise FileNotFoundError(f"{_APP_HTML_ENV} 指向的不是文件: {path}")
        return path.read_text(encoding="utf-8")
    return files("vivado_mcp").joinpath("web/console.html").read_text(encoding="utf-8")


def _console_html_fingerprint() -> str:
    """返回 web/console.html 的轻量指纹 (mtime_ns:size)，用于独立浏览器页自动感知前端更新。"""
    override = os.environ.get(_APP_HTML_ENV, "").strip()
    if override:
        cand = Path(override).expanduser()
    else:
        cand = Path(__file__).resolve().parents[1] / "web" / "console.html"
    try:
        st = cand.stat()
        return f"{int(st.st_mtime_ns)}:{int(st.st_size)}"
    except OSError:
        return ""


@mcp.resource(
    CONSOLE_APP_URI,
    name="Vivado 控制台",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def vivado_console_html() -> str:
    """提供自包含单文件 Vivado 控制台 MCP App HTML。"""
    return read_console_html()


def read_build_card_html() -> str:
    """读取对话内轻量 Vivado 构建实时微卡片 HTML；支持环境变量热覆盖。"""
    override = os.environ.get(_BUILD_CARD_HTML_ENV, "").strip()
    if override:
        path = Path(override).expanduser().resolve(strict=True)
        if not path.is_file():
            raise FileNotFoundError(f"{_BUILD_CARD_HTML_ENV} 指向的不是文件: {path}")
        return path.read_text(encoding="utf-8")
    return files("vivado_mcp").joinpath("web/build_card.html").read_text(encoding="utf-8")


@mcp.resource(
    BUILD_CARD_URI,
    name="Vivado 构建实时卡片",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def vivado_build_card_html() -> str:
    """提供轻量对话内嵌 Vivado 构建进度与结果微卡片 MCP App HTML。"""
    return read_build_card_html()


def _extract_loopback_url(snap: dict[str, Any]) -> str:
    for key in ("url", "local_url", "view_url"):
        val = snap.get(key)
        if isinstance(val, str) and val.startswith("http://127.0.0.1:"):
            return val
    return ""


def _sanitize_monitor_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    cleaned = copy.deepcopy(snap)
    reports = []
    for rep in cleaned.get("reports") or []:
        if isinstance(rep, dict):
            item = dict(rep)
            item.pop("text", None)
            reports.append(item)
    cleaned["reports"] = reports
    loopback_url = _extract_loopback_url(cleaned)
    if loopback_url:
        cleaned["url"] = loopback_url
    return cleaned


def _sanitize_debug_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    cleaned = copy.deepcopy(snap)
    loopback_url = _extract_loopback_url(cleaned)
    if loopback_url:
        cleaned["url"] = loopback_url
    return cleaned


def _local_web_info(app_ctx: AppContext) -> dict[str, Any]:
    pref = preferred_console_port()
    standalone = is_standalone_console_mode()
    srv = getattr(app_ctx, "console_http", None)
    url = getattr(srv, "url", "") if srv is not None else ""
    if isinstance(url, str) and url.startswith("http://127.0.0.1:"):
        host_port = getattr(srv, "host_port", "") or urlsplit(url).netloc
        return {
            "running": True,
            "url": url,
            "host_port": host_port,
            "preferred_port": pref,
            "shared_hub": False,
            "standalone": standalone,
        }
    shared_url = getattr(app_ctx, "console_shared_url", "")
    if isinstance(shared_url, str) and shared_url.startswith("http://127.0.0.1:"):
        return {
            "running": True,
            "url": shared_url,
            "host_port": urlsplit(shared_url).netloc,
            "preferred_port": pref,
            "shared_hub": True,
            "standalone": True,
        }
    return {
        "running": False,
        "url": "",
        "host_port": "",
        "preferred_port": pref,
        "shared_hub": False,
        "standalone": standalone,
    }


async def ensure_console_http(
    app_ctx: AppContext,
    *,
    open_browser: bool = False,
    job_id: str | None = None,
    inspected_path: str | None = None,
) -> dict[str, Any]:
    """确保轻量级本机回环控制台 HTTP 服务已启动（优先复用或拉起独立常驻 18765 控制台）。"""
    loop = asyncio.get_running_loop()
    if app_ctx.console_http is not None and getattr(app_ctx.console_http, "is_running", False):
        app_ctx.console_http.set_loop(loop)
        url = await asyncio.to_thread(app_ctx.console_http.start)
    else:
        pref = preferred_console_port()
        existing = (
            await asyncio.to_thread(probe_existing_console_hub, pref)
            if pref > 0
            else None
        )
        if existing:
            app_ctx.console_shared_url = existing
            url = existing
        else:
            spawned: str | None = None
            allow_standalone_spawn = (
                pref > 0
                and not is_standalone_console_mode()
                and not os.environ.get("PYTEST_CURRENT_TEST")
                and os.environ.get("OTTER_CONSOLE_IN_PROCESS", "").strip().lower()
                not in {"1", "true", "yes"}
            )
            if allow_standalone_spawn:
                spawned = await asyncio.to_thread(
                    spawn_standalone_console_hub, pref, wait_ready_sec=3.0
                )
            if spawned:
                app_ctx.console_shared_url = spawned
                url = spawned
            else:
                app_ctx.console_shared_url = ""
                if app_ctx.console_http is None:
                    app_ctx.console_http = ConsoleHttpServer(app_ctx, loop=loop, port=pref)
                else:
                    app_ctx.console_http.set_loop(loop)
                try:
                    url = await asyncio.to_thread(app_ctx.console_http.start)
                except OSError:
                    if pref == 0:
                        raise
                    recheck = await asyncio.to_thread(probe_existing_console_hub, pref)
                    if recheck:
                        app_ctx.console_http = None
                        app_ctx.console_shared_url = recheck
                        url = recheck
                    else:
                        fallback_srv = ConsoleHttpServer(app_ctx, loop=loop, port=0)
                        app_ctx.console_http = fallback_srv
                        url = await asyncio.to_thread(fallback_srv.start)

    if app_ctx.console_http is not None and (job_id or inspected_path):
        app_ctx.console_http.set_selection(
            job_id=job_id,
            inspected_path=inspected_path,
        )
    if open_browser and url:
        launch_url = (
            f"{url.rstrip('/')}/?job={quote(job_id.strip(), safe='')}"
            if isinstance(job_id, str) and job_id.strip()
            else url
        )
        try:
            await asyncio.to_thread(open_console_app_window, launch_url)
        except Exception as exc:
            logger.warning("自动打开控制台窗口失败: %s", exc)
    return _local_web_info(app_ctx)


def _json_byte_len(obj: Any) -> int:
    return len(
        json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def _shrink_payload(
    payload: dict[str, Any], limit_bytes: int = _MAX_STRUCTURED_BYTES
) -> dict[str, Any]:
    """保证 structuredContent 严格低于 256 KiB，不触碰轨迹 1 MiB 上限。"""
    if _json_byte_len(payload) <= limit_bytes:
        return payload

    def _clone_item_shallow(it: Any) -> Any:
        if not isinstance(it, dict):
            return it
        out = dict(it)
        if isinstance(out.get("diagnostics"), dict):
            out["diagnostics"] = dict(out["diagnostics"])
        if isinstance(out.get("pipeline"), dict):
            out["pipeline"] = dict(out["pipeline"])
        if isinstance(out.get("timing"), dict):
            out["timing"] = dict(out["timing"])
        return out

    trimmed = dict(payload)
    for bucket_key in ("batch_jobs", "inspected_targets", "remote_runs"):
        if isinstance(trimmed.get(bucket_key), list):
            trimmed[bucket_key] = [_clone_item_shallow(it) for it in trimmed[bucket_key]]
    if isinstance(trimmed.get("project_contexts"), dict):
        trimmed["project_contexts"] = {
            k: dict(v) if isinstance(v, dict) else v
            for k, v in trimmed["project_contexts"].items()
        }
    if isinstance(trimmed.get("run_monitors"), list):
        mons: list[Any] = []
        for mon in trimmed["run_monitors"]:
            if not isinstance(mon, dict):
                mons.append(mon)
                continue
            mc = dict(mon)
            if isinstance(mc.get("run"), dict):
                mc["run"] = dict(mc["run"])
            if isinstance(mc.get("reports"), list):
                reps: list[Any] = []
                for rep in mc["reports"]:
                    if isinstance(rep, dict):
                        rc = dict(rep)
                        if isinstance(rc.get("summary"), dict):
                            rc["summary"] = dict(rc["summary"])
                        reps.append(rc)
                    else:
                        reps.append(rep)
                mc["reports"] = reps
            mons.append(mc)
        trimmed["run_monitors"] = mons
    if isinstance(trimmed.get("system"), dict):
        trimmed["system"] = dict(trimmed["system"])
    for bucket_key in ("batch_jobs", "inspected_targets", "remote_runs"):
        for item in trimmed.get(bucket_key) or []:
            if isinstance(item, dict):
                item["log_tail"] = (item.get("log_tail") or [])[-12:]
                if "phases" in item:
                    item["phases"] = (item.get("phases") or [])[-15:]
                diag = item.get("diagnostics") or {}
                diag.pop("warning_items", None)
                if "all_issues" in diag:
                    diag["all_issues"] = (diag.get("all_issues") or [])[:15]
    if _json_byte_len(trimmed) <= limit_bytes:
        return trimmed

    for bucket_key in ("batch_jobs", "inspected_targets", "remote_runs"):
        items = list(trimmed.get(bucket_key) or [])
        running_items = [
            it
            for it in items
            if isinstance(it, dict) and str(it.get("status") or "").lower() in {"running", "queued"}
        ]
        other_items = [
            it
            for it in items
            if not (
                isinstance(it, dict)
                and str(it.get("status") or "").lower() in {"running", "queued"}
            )
        ]
        trimmed[bucket_key] = (running_items + other_items)[:12]
        for item in trimmed[bucket_key]:
            if isinstance(item, dict):
                is_run = str(item.get("status") or "").lower() in {"running", "queued"}
                item["log_tail"] = (item.get("log_tail") or [])[-6:] if is_run else []
                if "phases" in item:
                    item["phases"] = (item.get("phases") or [])[-6:] if is_run else []
                item.pop("forensics", None)
                item["reports"] = (item.get("reports") or [])[:20]
                pipe = item.get("pipeline")
                if isinstance(pipe, dict) and isinstance(pipe.get("sub_runs"), list):
                    pipe["sub_runs"] = pipe["sub_runs"][: (8 if is_run else 4)]
                diag = item.get("diagnostics") or {}
                if "all_issues" in diag:
                    diag["all_issues"] = (diag.get("all_issues") or [])[:8]
                diag["top_issues"] = (diag.get("top_issues") or [])[:5]
                t_obj = item.get("timing")
                if isinstance(t_obj, dict) and isinstance(t_obj.get("violating_paths"), list):
                    t_obj["violating_paths"] = t_obj["violating_paths"][:3]
    p_ctxs = trimmed.get("project_contexts")
    if isinstance(p_ctxs, dict):
        for pctx in p_ctxs.values():
            if isinstance(pctx, dict) and isinstance(pctx.get("artifacts"), list):
                pctx["artifacts"] = pctx["artifacts"][:6]
    for mon in trimmed.get("run_monitors") or []:
        if isinstance(mon, dict):
            run = mon.get("run")
            if isinstance(run, dict):
                run["tail"] = (run.get("tail") or [])[-10:]
            for rep in mon.get("reports") or []:
                if isinstance(rep, dict):
                    summary = rep.get("summary")
                    if isinstance(summary, dict) and isinstance(summary.get("resources"), list):
                        summary["resources"] = summary["resources"][:12]
    if _json_byte_len(trimmed) <= limit_bytes:
        return trimmed

    # 极端场景下逐级削减列表与明文明细，确保绝对满足 <= limit_bytes 硬上限
    for bucket_key in ("batch_jobs", "inspected_targets", "remote_runs"):
        for item in trimmed.get(bucket_key) or []:
            if isinstance(item, dict):
                item["reports"] = []
                diag = item.get("diagnostics")
                if isinstance(diag, dict):
                    if "all_issues" in diag:
                        diag["all_issues"] = []
                    diag["top_issues"] = (diag.get("top_issues") or [])[:2]
                t_obj = item.get("timing")
                if isinstance(t_obj, dict):
                    t_obj.pop("violating_paths", None)
    trimmed.pop("project_contexts", None)
    for mon in trimmed.get("run_monitors") or []:
        if isinstance(mon, dict):
            run = mon.get("run")
            if isinstance(run, dict):
                run["tail"] = []
            mon["reports"] = (mon.get("reports") or [])[:4]
    if _json_byte_len(trimmed) <= limit_bytes:
        return trimmed

    for bucket_key in ("batch_jobs", "inspected_targets", "remote_runs"):
        for item in trimmed.get(bucket_key) or []:
            if isinstance(item, dict):
                item.pop("eta", None)
    for mon in trimmed.get("run_monitors") or []:
        if isinstance(mon, dict):
            mon.pop("eta", None)
            run = mon.get("run")
            if isinstance(run, dict):
                run.pop("eta", None)
    if _json_byte_len(trimmed) <= limit_bytes:
        return trimmed

    for keep in (8, 4, 2, 1, 0):
        for list_key in (
            "batch_jobs",
            "inspected_targets",
            "remote_runs",
            "run_monitors",
            "debug_sessions",
            "sessions",
            "vivado_installs",
        ):
            val = trimmed.get(list_key)
            if isinstance(val, list) and len(val) > keep:
                trimmed[list_key] = val[:keep]
        sys_obj = trimmed.get("system")
        if isinstance(sys_obj, dict) and isinstance(sys_obj.get("eda_processes"), list):
            if len(sys_obj["eda_processes"]) > keep:
                sys_obj["eda_processes"] = sys_obj["eda_processes"][:keep]
        if _json_byte_len(trimmed) <= limit_bytes:
            return trimmed

    return trimmed


def _build_known_eda_pids(
    sessions: list[dict[str, Any]],
    batch_jobs: list[dict[str, Any]],
    remote_runs: list[dict[str, Any]],
    local_client: str,
) -> tuple[dict[int, dict[str, Any]], bool]:
    known: dict[int, dict[str, Any]] = {}
    has_attached_gui = False
    local_pid = os.getpid()

    for s in sessions:
        if not isinstance(s, dict):
            continue
        mode = str(s.get("mode") or "").lower()
        owner = str(s.get("owner") or "").lower()
        is_gui = (
            mode in {"gui", "attached_gui", "external_gui", "attach", "external"}
            or bool(s.get("attached"))
            or bool(s.get("attached_external"))
            or owner == "external"
        )
        if is_gui:
            has_attached_gui = True
        pid = s.get("pid")
        info = {
            "owner_client": local_client if owner != "external" else "GUI",
            "owner_pid": local_pid,
            "owner_alive": True,
            "label": str(s.get("session_id") or ""),
            "is_attached_gui": is_gui,
        }
        if isinstance(pid, int) and pid > 0:
            known[pid] = info
        elif s.get("is_alive") and not is_gui and local_pid not in known:
            known[local_pid] = info

    for job in batch_jobs:
        if not isinstance(job, dict) or job.get("status") != "running":
            continue
        pid = job.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            raw_opid = job.get("owner_pid")
            opid = (
                raw_opid
                if isinstance(raw_opid, int) and not isinstance(raw_opid, bool) and raw_opid > 0
                else None
            )
            if job.get("is_local_owner"):
                owner_alive = True
            elif opid is not None:
                owner_alive = is_pid_alive(opid)
            else:
                owner_alive = False
            known[pid] = {
                "owner_client": str(
                    job.get("client") or (local_client if job.get("is_local_owner") else "")
                ),
                "owner_pid": opid,
                "owner_alive": owner_alive,
                "label": str(job.get("top") or job.get("job_id") or ""),
                "is_attached_gui": False,
            }

    for rr in remote_runs:
        if not isinstance(rr, dict):
            continue
        mode = str(rr.get("mode") or "").lower()
        is_gui = mode in {"gui", "attached_gui", "external_gui", "attach", "external"}
        alive = bool(rr.get("alive"))
        if alive and is_gui:
            has_attached_gui = True
        label = str(rr.get("project_name") or rr.get("run_name") or rr.get("session_id") or "")
        info = {
            "owner_client": str(rr.get("client") or ""),
            "owner_pid": rr.get("owner_pid") if isinstance(rr.get("owner_pid"), int) else None,
            "owner_alive": alive,
            "label": label,
            "is_attached_gui": is_gui,
        }
        vpid = rr.get("vivado_pid")
        if isinstance(vpid, int) and vpid > 0:
            known[vpid] = info
        opid = rr.get("owner_pid")
        if alive and isinstance(opid, int) and opid > 0 and opid not in known:
            known[opid] = info

    return known, has_attached_gui


_GENERIC_CLIENTS = frozenset({"", "CLI", "外部"})


def _collect_pids_needing_attribution(
    batch_jobs: list[dict[str, Any]],
    remote_runs: list[dict[str, Any]],
) -> list[int]:
    pids: list[int] = []
    for job in batch_jobs:
        if not isinstance(job, dict) or str(job.get("status") or "").lower() != "running":
            continue
        if str(job.get("client") or "").strip() not in _GENERIC_CLIENTS:
            continue
        for key_name in ("pid", "owner_pid"):
            val = job.get(key_name)
            if isinstance(val, int) and val > 0:
                pids.append(val)
    for rr in remote_runs:
        if not isinstance(rr, dict):
            continue
        if not (rr.get("alive") or str(rr.get("status") or "").lower() == "running"):
            continue
        if str(rr.get("client") or "").strip() not in _GENERIC_CLIENTS:
            continue
        for key_name in ("vivado_pid", "owner_pid"):
            val = rr.get(key_name)
            if isinstance(val, int) and val > 0:
                pids.append(val)
    return pids


def _backfill_inferred_clients(
    batch_jobs: list[dict[str, Any]],
    remote_runs: list[dict[str, Any]],
    inferred_clients: dict[int, tuple[str, int | None]],
) -> None:
    if not inferred_clients:
        return
    for job in batch_jobs:
        if not isinstance(job, dict) or str(job.get("status") or "").lower() != "running":
            continue
        if str(job.get("client") or "").strip() not in _GENERIC_CLIENTS:
            continue
        hit = None
        for key_name in ("pid", "owner_pid"):
            val = job.get(key_name)
            if isinstance(val, int) and val in inferred_clients:
                hit = inferred_clients[val]
                break
        if hit:
            job["client"] = hit[0]
            if not job.get("owner_pid") and hit[1]:
                job["owner_pid"] = hit[1]
    for rr in remote_runs:
        if not isinstance(rr, dict):
            continue
        if not (rr.get("alive") or str(rr.get("status") or "").lower() == "running"):
            continue
        if str(rr.get("client") or "").strip() not in _GENERIC_CLIENTS:
            continue
        hit = None
        for key_name in ("owner_pid", "vivado_pid"):
            val = rr.get(key_name)
            if isinstance(val, int) and val in inferred_clients:
                hit = inferred_clients[val]
                break
        if hit:
            rr["client"] = hit[0]
            if not rr.get("owner_pid") and hit[1]:
                rr["owner_pid"] = hit[1]


def _norm_proj_key(path_str: str) -> str:
    return str(path_str or "").strip().replace("\\", "/").rstrip("/").lower()


def _enrich_etas_sync(
    batch_jobs: list[dict[str, Any]],
    remote_runs: list[dict[str, Any]],
    run_monitors: list[dict[str, Any]],
    inspected_targets: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    project_contexts: dict[str, dict[str, Any]] = {}
    scanned_roots: set[str] = set()
    runs_sig_memo: dict[str, tuple[int, ...]] = {}
    hier_cache_sig = _quick_path_mtime_sig(str(_hier_cache_dir()))
    can_cache_enrich = (
        enrich_batch_job_from_runs is _ORIG_ENRICH_BATCH_JOB
        and enrich_remote_run_from_runs is _ORIG_ENRICH_REMOTE_RUN
        and compute_build_eta is _ORIG_COMPUTE_BUILD_ETA
        and compute_build_pipeline is _ORIG_COMPUTE_BUILD_PIPELINE
        and infer_toolchain_meta is _ORIG_INFER_TOOLCHAIN_META
    )

    def _remember_project_context(xpr_path: Any, runs_dir: Any) -> None:
        raw_xpr = str(xpr_path or "").strip()
        raw_rd = str(runs_dir or "").strip()
        if not raw_xpr and not raw_rd:
            return
        hint_root = ""
        if raw_xpr:
            hint_root = str(Path(raw_xpr).parent)
        elif raw_rd and Path(raw_rd).name.lower().endswith(".runs"):
            hint_root = str(Path(raw_rd).parent)
        hkey = _norm_proj_key(hint_root)
        if hkey and hkey in scanned_roots:
            return
        if hkey:
            scanned_roots.add(hkey)
        ctx_key = (os.path.normcase(raw_xpr), os.path.normcase(raw_rd))
        ctx_info: dict[str, Any] | None = None
        use_ctx_cache = collect_project_context is _ORIG_COLLECT_PROJECT_CONTEXT
        if use_ctx_cache:
            now_c = time.monotonic()
            with _STATE_CACHE_LOCK:
                hit = _PROJECT_CTX_CACHE.get(ctx_key)
                if hit is not None and (now_c - hit[0]) < _PROJECT_CTX_TTL_SEC:
                    ctx_info = hit[1]
                    if ctx_info and ctx_info.get("project_root"):
                        pkey = _norm_proj_key(ctx_info["project_root"])
                        scanned_roots.add(pkey)
                        project_contexts[pkey] = ctx_info
                    return
        ctx_info = collect_project_context(xpr_path=raw_xpr or None, runs_dir=raw_rd or None)
        if use_ctx_cache:
            with _STATE_CACHE_LOCK:
                if len(_PROJECT_CTX_CACHE) >= 32:
                    _PROJECT_CTX_CACHE.clear()
                _PROJECT_CTX_CACHE[ctx_key] = (time.monotonic(), copy.deepcopy(ctx_info))
        if ctx_info and ctx_info.get("project_root"):
            pkey = _norm_proj_key(ctx_info["project_root"])
            scanned_roots.add(pkey)
            project_contexts[pkey] = ctx_info

    finished_enriched = 0
    for job in batch_jobs:
        if not isinstance(job, dict):
            continue
        job_status = str(job.get("status") or "").lower()
        is_active_job = job_status in {"running", "queued"}
        if not is_active_job:
            if finished_enriched >= 14:
                with contextlib.suppress(Exception):
                    role, script_label = classify_batch_job_role(job)
                    job["job_role"] = role
                    job["script_label"] = script_label
                with contextlib.suppress(Exception):
                    job["tool_meta"] = infer_toolchain_meta(
                        part=str(job.get("part") or ""),
                        version=str(job.get("vivado_version") or ""),
                        profile=str(job.get("profile") or ""),
                        vivado_path=str(job.get("vivado_path") or ""),
                    )
                continue
            finished_enriched += 1
        cache_key: tuple[Any, ...] | None = None
        if can_cache_enrich and job_status not in {"running", "queued"} and not job.get("external"):
            rsig = _quick_runs_sig(
                str(job.get("xpr_path") or ""),
                str(job.get("runs_dir") or ""),
                str(job.get("output_dir") or ""),
                runs_sig_memo,
            )
            cache_key = (
                "batch",
                str(job.get("job_id") or ""),
                job_status,
                job.get("finished_at"),
                job.get("elapsed_sec"),
                str(job.get("part") or ""),
                str(job.get("top") or ""),
                str(job.get("vivado_version") or ""),
                str(job.get("profile") or ""),
                str(job.get("xpr_path") or ""),
                str(job.get("runs_dir") or ""),
                str(job.get("output_dir") or ""),
                str(job.get("log_path") or ""),
                rsig,
                hier_cache_sig,
            )
            with _STATE_CACHE_LOCK:
                cached = _ENRICH_ITEM_CACHE.get(cache_key)
            if cached is not None:
                for k, v in cached.items():
                    job[k] = v
                with contextlib.suppress(Exception):
                    _remember_project_context(job.get("xpr_path"), job.get("runs_dir"))
                continue
        with contextlib.suppress(Exception):
            enrich_batch_job_from_runs(job)
        with contextlib.suppress(Exception):
            backfill_violating_paths_for_item(job)
        with contextlib.suppress(Exception):
            eta = compute_build_eta(
                status=str(job.get("status") or ""),
                kind=str(job.get("kind") or ""),
                project=str(job.get("project") or ""),
                top=str(job.get("top") or ""),
                part=str(job.get("part") or ""),
                xpr_path=str(job.get("xpr_path") or ""),
                runs_dir=job.get("runs_dir") or None,
                output_dir=job.get("output_dir") or None,
                log_path=job.get("log_path") or None,
                tcl_path=job.get("tcl_path") or None,
                elapsed_sec=job.get("elapsed_sec"),
                started_at=job.get("started_at"),
                finished_at=job.get("finished_at"),
            )
            if eta is not None:
                job["eta"] = eta
        with contextlib.suppress(Exception):
            pipe = compute_build_pipeline(job, source="batch_job")
            if pipe is not None:
                job["pipeline"] = pipe
        with contextlib.suppress(Exception):
            role, script_label = classify_batch_job_role(job)
            job["job_role"] = role
            job["script_label"] = script_label
        with contextlib.suppress(Exception):
            job["tool_meta"] = infer_toolchain_meta(
                part=str(job.get("part") or ""),
                version=str(job.get("vivado_version") or ""),
                profile=str(job.get("profile") or ""),
                vivado_path=str(job.get("vivado_path") or ""),
            )
        with contextlib.suppress(Exception):
            _enrich_hier_and_dcp_for_item(job)
        if cache_key is not None:
            snap = {k: copy.deepcopy(job[k]) for k in _ENRICH_CACHED_FIELDS if k in job}
            with _STATE_CACHE_LOCK:
                if len(_ENRICH_ITEM_CACHE) >= 128:
                    _ENRICH_ITEM_CACHE.clear()
                _ENRICH_ITEM_CACHE[cache_key] = snap
        with contextlib.suppress(Exception):
            _remember_project_context(job.get("xpr_path"), job.get("runs_dir"))

    for rr in remote_runs:
        if not isinstance(rr, dict):
            continue
        rr_status = str(rr.get("status") or rr.get("state") or "").lower()
        rr_cache_key: tuple[Any, ...] | None = None
        if can_cache_enrich and not rr.get("alive") and rr_status not in {"running", "queued"}:
            rsig = _quick_runs_sig(
                str(rr.get("xpr_path") or ""),
                str(rr.get("runs_dir") or rr.get("run_dir") or ""),
                "",
                runs_sig_memo,
            )
            rr_cache_key = (
                "remote",
                str(rr.get("entry_id") or rr.get("session_id") or ""),
                rr_status,
                rr.get("updated_at"),
                str(rr.get("part") or ""),
                str(rr.get("xpr_path") or ""),
                str(rr.get("runs_dir") or rr.get("run_dir") or ""),
                rsig,
                hier_cache_sig,
            )
            with _STATE_CACHE_LOCK:
                cached_rr = _ENRICH_ITEM_CACHE.get(rr_cache_key)
            if cached_rr is not None:
                for k, v in cached_rr.items():
                    rr[k] = v
                with contextlib.suppress(Exception):
                    _remember_project_context(
                        rr.get("xpr_path"), rr.get("runs_dir") or rr.get("run_dir")
                    )
                continue
        with contextlib.suppress(Exception):
            enrich_remote_run_from_runs(rr)
        with contextlib.suppress(Exception):
            backfill_violating_paths_for_item(rr)
        with contextlib.suppress(Exception):
            eta = compute_build_eta(
                status=str(rr.get("status") or rr.get("state") or ""),
                run_name=str(rr.get("run_name") or ""),
                target_step=str(rr.get("target_step") or ""),
                project=str(rr.get("project_name") or ""),
                top=str(rr.get("top") or ""),
                part=str(rr.get("part") or ""),
                xpr_path=str(rr.get("xpr_path") or ""),
                run_dir=rr.get("run_dir") or None,
                log_path=rr.get("log_path") or None,
                elapsed_sec=rr.get("elapsed_sec"),
            )
            if eta is not None:
                rr["eta"] = eta
        with contextlib.suppress(Exception):
            pipe = compute_build_pipeline(rr, source="remote_run")
            if pipe is not None:
                rr["pipeline"] = pipe
                if pipe.get("build_elapsed_sec") is not None:
                    if rr.get("elapsed_sec") is not None and "session_uptime_sec" not in rr:
                        rr["session_uptime_sec"] = rr["elapsed_sec"]
                    rr["build_elapsed_sec"] = pipe["build_elapsed_sec"]
        with contextlib.suppress(Exception):
            rr["tool_meta"] = infer_toolchain_meta(
                part=str(rr.get("part") or ""),
                version=str(rr.get("vivado_version") or ""),
                profile=str(rr.get("profile") or ""),
                vivado_path=str(rr.get("vivado_path") or ""),
            )
        with contextlib.suppress(Exception):
            _enrich_hier_and_dcp_for_item(rr)
        if rr_cache_key is not None:
            snap_rr = {k: copy.deepcopy(rr[k]) for k in _ENRICH_CACHED_FIELDS if k in rr}
            with _STATE_CACHE_LOCK:
                if len(_ENRICH_ITEM_CACHE) >= 128:
                    _ENRICH_ITEM_CACHE.clear()
                _ENRICH_ITEM_CACHE[rr_cache_key] = snap_rr
        with contextlib.suppress(Exception):
            _remember_project_context(rr.get("xpr_path"), rr.get("runs_dir") or rr.get("run_dir"))

    for mon in run_monitors:
        if not isinstance(mon, dict):
            continue
        run = mon.get("run")
        if not isinstance(run, dict) or not run:
            continue
        with contextlib.suppress(Exception):
            eta = compute_build_eta(
                status=str(run.get("state") or mon.get("connection") or ""),
                run_name=str(mon.get("run_name") or ""),
                target_step=str(mon.get("target_step") or ""),
                project=str(run.get("project") or ""),
                top=str(run.get("top") or ""),
                xpr_path=str(run.get("project_file") or ""),
                run_dir=run.get("directory") or None,
                log_path=run.get("log_path") or None,
                elapsed_sec=run.get("elapsed"),
            )
            if eta is not None:
                mon["eta"] = eta
        with contextlib.suppress(Exception):
            mon_view = {
                "status": str(run.get("state") or mon.get("connection") or ""),
                "run_name": str(mon.get("run_name") or ""),
                "target_step": str(mon.get("target_step") or ""),
                "project": str(run.get("project") or ""),
                "top": str(run.get("top") or ""),
                "xpr_path": str(run.get("project_file") or ""),
                "run_dir": run.get("directory") or None,
                "log_path": run.get("log_path") or None,
                "elapsed_sec": run.get("elapsed"),
                "diagnostics": run.get("diagnostics") or {},
                "eta": mon.get("eta"),
            }
            pipe = compute_build_pipeline(mon_view, source="run_monitor")
            if pipe is not None:
                mon["pipeline"] = pipe
        with contextlib.suppress(Exception):
            mon["tool_meta"] = infer_toolchain_meta(
                part=str(run.get("part") or ""),
                version=str(run.get("version") or ""),
            )
        with contextlib.suppress(Exception):
            _remember_project_context(run.get("project_file"), run.get("directory"))

    for insp in inspected_targets:
        if not isinstance(insp, dict):
            continue
        insp_status = str(insp.get("status") or "").lower()
        insp_cache_key: tuple[Any, ...] | None = None
        if can_cache_enrich and insp_status not in {"running", "queued"}:
            rsig = _quick_runs_sig(
                str(insp.get("xpr_path") or ""),
                str(insp.get("output_dir") or ""),
                str(insp.get("output_dir") or ""),
                runs_sig_memo,
            )
            insp_cache_key = (
                "inspected",
                str(insp.get("target_path") or ""),
                insp_status,
                insp.get("inspected_at"),
                str(insp.get("part") or ""),
                str(insp.get("vivado_version") or ""),
                rsig,
                hier_cache_sig,
            )
            with _STATE_CACHE_LOCK:
                cached_insp = _ENRICH_ITEM_CACHE.get(insp_cache_key)
            if cached_insp is not None:
                for k, v in cached_insp.items():
                    insp[k] = v
                with contextlib.suppress(Exception):
                    _remember_project_context(insp.get("xpr_path"), insp.get("output_dir"))
                continue
        with contextlib.suppress(Exception):
            backfill_violating_paths_for_item(insp)
        with contextlib.suppress(Exception):
            eta = compute_build_eta(
                status=str(insp.get("status") or ""),
                kind=str(insp.get("kind") or ""),
                project=str(insp.get("project") or ""),
                top=str(insp.get("top") or ""),
                part=str(insp.get("part") or ""),
                xpr_path=str(insp.get("xpr_path") or ""),
                output_dir=insp.get("output_dir") or None,
                log_path=insp.get("log_path") or None,
                runs=insp.get("runs") if isinstance(insp.get("runs"), list) else None,
            )
            if eta is not None:
                insp["eta"] = eta
        with contextlib.suppress(Exception):
            pipe = compute_build_pipeline(insp, source="inspected")
            if pipe is not None:
                insp["pipeline"] = pipe
        with contextlib.suppress(Exception):
            insp["tool_meta"] = infer_toolchain_meta(
                part=str(insp.get("part") or ""),
                version=str(insp.get("vivado_version") or ""),
            )
        with contextlib.suppress(Exception):
            _enrich_hier_and_dcp_for_item(insp)
        if insp_cache_key is not None:
            snap_insp = {k: copy.deepcopy(insp[k]) for k in _ENRICH_CACHED_FIELDS if k in insp}
            with _STATE_CACHE_LOCK:
                if len(_ENRICH_ITEM_CACHE) >= 128:
                    _ENRICH_ITEM_CACHE.clear()
                _ENRICH_ITEM_CACHE[insp_cache_key] = snap_insp
        with contextlib.suppress(Exception):
            _remember_project_context(insp.get("xpr_path"), insp.get("output_dir"))

    return project_contexts


async def collect_console_state(
    app_ctx: AppContext,
    *,
    inspect_path: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
    """收集 Vivado 控制台完整聚合状态（MCP App 与 Local Web 共用）。"""
    inspect_error = ""
    inspected_entry: dict[str, Any] | None = None
    if inspect_path and inspect_path.strip():
        try:
            inspected_entry = await asyncio.to_thread(
                app_ctx.batch_jobs.inspect_and_remember, inspect_path.strip()
            )
        except (ValueError, OSError) as exc:
            inspect_error = str(exc)

    async def _recover_shared_hub() -> None:
        if app_ctx.console_http is not None:
            return
        shared_url = getattr(app_ctx, "console_shared_url", "")
        if not isinstance(shared_url, str) or not shared_url.startswith("http://127.0.0.1:"):
            return
        shared_port = urlsplit(shared_url).port
        still_alive = (
            await asyncio.to_thread(
                probe_existing_console_hub, shared_port, timeout=0.1
            )
            if shared_port
            else None
        )
        if not still_alive:
            app_ctx.console_shared_url = ""
            with contextlib.suppress(OSError):
                await ensure_console_http(app_ctx, open_browser=False)

    async def _safe_sessions() -> list[dict[str, Any]]:
        global _SESSIONS_CACHE
        use_sess_cache = not os.environ.get("PYTEST_CURRENT_TEST")
        sm_id = id(app_ctx.session_manager)
        if use_sess_cache:
            now_s = time.monotonic()
            with _STATE_CACHE_LOCK:
                if (
                    _SESSIONS_CACHE is not None
                    and _SESSIONS_CACHE[1] == sm_id
                    and (now_s - _SESSIONS_CACHE[0]) < _SESSIONS_TTL_SEC
                ):
                    return copy.deepcopy(_SESSIONS_CACHE[2])
        try:
            res = await app_ctx.session_manager.list_sessions(probe_external=True)
        except Exception:
            try:
                res = await app_ctx.session_manager.list_sessions(probe_external=False)
            except Exception:
                res = []
        if use_sess_cache:
            with _STATE_CACHE_LOCK:
                _SESSIONS_CACHE = (time.monotonic(), sm_id, copy.deepcopy(res))
        return res

    def _safe_remote_runs() -> list[dict[str, Any]]:
        shared_reg = getattr(app_ctx, "shared_registry", None)
        if shared_reg is None:
            return []
        try:
            return shared_reg.list_remote_runs(exclude_owner_pid=os.getpid())
        except Exception:
            return []

    hub_task = asyncio.create_task(_recover_shared_hub())
    sessions_task = asyncio.create_task(_safe_sessions())
    installs_task = asyncio.to_thread(_cached_list_vivado_installations)
    inspected_task = asyncio.to_thread(app_ctx.batch_jobs.list_inspected)
    jobs_task = asyncio.to_thread(app_ctx.batch_jobs.list_jobs, limit=30)
    remote_task = asyncio.to_thread(_safe_remote_runs)

    _, sessions, vivado_installs, inspected_targets, batch_jobs, remote_runs = (
        await asyncio.gather(
            hub_task,
            sessions_task,
            installs_task,
            inspected_task,
            jobs_task,
            remote_task,
        )
    )
    run_monitors = [
        _sanitize_monitor_snapshot(s) for s in app_ctx.run_monitors.snapshots()
    ]
    debug_sessions = [
        _sanitize_debug_snapshot(s) for s in app_ctx.debug_services.snapshots()
    ]

    pids_to_infer = _collect_pids_needing_attribution(batch_jobs, remote_runs)
    if pids_to_infer:
        inferred_clients = await asyncio.to_thread(infer_pids_clients, pids_to_infer)
        _backfill_inferred_clients(batch_jobs, remote_runs, inferred_clients)

    local_client = detect_client_source()
    known_pids, has_attached_gui = _build_known_eda_pids(
        sessions, batch_jobs, remote_runs, local_client
    )
    system = await asyncio.to_thread(
        _cached_collect_system_telemetry, known_pids, has_attached_gui=has_attached_gui
    )
    ext_jobs, ext_roots = await asyncio.to_thread(
        _synthesize_external_vivado_jobs, system, batch_jobs
    )
    remote_store = app_ctx.batch_jobs.jobs_dir.parent / "remote_builds.json"
    (
        remote_hosts_info,
        remote_linux_jobs,
        remote_fetched_roots,
        tracked_remote_raw,
    ) = await asyncio.to_thread(
        build_console_remote_payload, store_path=remote_store, trigger_bg_poll=False
    )
    schedule_active_remote_polls(tracked_remote_raw, store_path=remote_store)
    _set_external_allowed_roots([*ext_roots, *remote_fetched_roots])
    if ext_jobs:
        batch_jobs = [*ext_jobs, *batch_jobs]
    if remote_linux_jobs:
        batch_jobs = [*remote_linux_jobs, *batch_jobs]
    project_contexts = await asyncio.to_thread(
        _enrich_etas_sync, batch_jobs, remote_runs, run_monitors, inspected_targets
    )

    def _compute_concurrency_sync() -> dict[str, Any]:
        try:
            jobs_dir = getattr(app_ctx.batch_jobs, "jobs_dir", None)
            active_builds = collect_active_vivado_builds(
                batch_jobs=batch_jobs,
                remote_runs=remote_runs,
                sessions=sessions,
                telemetry=system,
                jobs_dir=jobs_dir,
            )
            commit_mem = get_host_commit_memory()
            ram_avail_gb = system.get("ram_avail_gb") if isinstance(system, dict) else None
            commit_avail_gb = (
                commit_mem.get("commit_avail_gb") if isinstance(commit_mem, dict) else None
            )
            cpu_count = int((system or {}).get("cpu_count") or os.cpu_count() or 8)
            orphan_count = int((system or {}).get("orphan_count") or 0)
            verdict = evaluate_vivado_admission(
                active_builds=active_builds,
                ram_avail_gb=(
                    float(ram_avail_gb) if isinstance(ram_avail_gb, (int, float)) else None
                ),
                commit_avail_gb=(
                    float(commit_avail_gb) if isinstance(commit_avail_gb, (int, float)) else None
                ),
                cpu_count=cpu_count,
                orphan_count=orphan_count,
            )
            return {
                "verdict": verdict["verdict"],
                "can_start_other_project": bool(verdict["can_start"]),
                "recommended_jobs": verdict["recommended_jobs"],
                "reason": verdict["reason"],
                "active_count": len(active_builds),
                "active_projects": [
                    {
                        "proj": b.get("proj") or "",
                        "path_short": b.get("path_short") or "",
                        "project_root": b.get("project_root") or "",
                        "mode": b.get("mode") or "",
                        "client": b.get("client") or "",
                        "pid": b.get("pid"),
                        "job_id": b.get("job_id") or "",
                        "phase": b.get("phase") or "",
                        "ram_gb": b.get("ram_gb"),
                    }
                    for b in active_builds[:8]
                ],
                "commit_avail_gb": commit_avail_gb,
            }
        except Exception:
            return {}

    concurrency_state = await asyncio.to_thread(_compute_concurrency_sync)

    busy, busy_reason = compute_worker_busy_state(app_ctx)
    local_web = _local_web_info(app_ctx)
    write_worker_proxy_state(
        busy=busy,
        busy_reason=busy_reason,
        console_port=(
            urlsplit(local_web["url"]).port
            if local_web.get("running") and not local_web.get("shared_hub")
            else None
        ),
    )
    backend_status = get_backend_reload_status(busy=busy, busy_reason=busy_reason)
    backend_status["html_fp"] = _console_html_fingerprint()
    if is_standalone_console_mode():
        backend_status["standalone"] = True
        backend_status["can_reload_now"] = not busy

    state: dict[str, Any] = {
        "client": local_client,
        "sessions": sessions,
        "run_monitors": run_monitors,
        "batch_jobs": batch_jobs,
        "remote_runs": remote_runs,
        "remote_hosts": remote_hosts_info,
        "debug_sessions": debug_sessions,
        "inspected_targets": inspected_targets,
        "project_contexts": project_contexts,
        "vivado_installs": vivado_installs,
        "local_web": local_web,
        "backend_status": backend_status,
        "system": system,
        "concurrency": concurrency_state,
        "server_time": time.time(),
    }
    return _shrink_payload(state), inspected_entry, inspect_error


def _read_guarded_report(
    app_ctx: AppContext,
    report_path: str,
    max_lines: int = 300,
) -> dict[str, Any]:
    """严格白名单根路径校验后有界读取 .rpt / .log 文件。"""
    if not report_path or not isinstance(report_path, str) or "\x00" in report_path:
        raise ValueError("无效的报告路径")

    raw_path = Path(report_path.strip()).expanduser()
    if _is_link_or_junction(raw_path):
        raise ValueError("安全策略拒绝读取符号链接或联接文件")

    resolved = raw_path.resolve(strict=True)
    if _is_link_or_junction(resolved) or not resolved.is_file():
        raise ValueError("目标不是可读普通文件")

    monitor_snaps = app_ctx.run_monitors.snapshots()
    allowed_roots = app_ctx.batch_jobs.allowed_report_roots(monitor_snaps)
    shared_reg = getattr(app_ctx, "shared_registry", None)
    seen_roots = {os.path.normcase(str(r)) for r in allowed_roots}
    if shared_reg is not None:
        for rr_root in shared_reg.allowed_report_roots():
            key = os.path.normcase(str(rr_root))
            if key not in seen_roots:
                seen_roots.add(key)
                allowed_roots.append(rr_root)
    for ext_r in _get_external_allowed_roots():
        key = os.path.normcase(str(ext_r))
        if key not in seen_roots:
            seen_roots.add(key)
            allowed_roots.append(ext_r)
    hcache = _hier_cache_dir()
    if hcache.is_dir():
        with contextlib.suppress(OSError):
            hc_res = hcache.resolve(strict=True)
            key = os.path.normcase(str(hc_res))
            if key not in seen_roots:
                seen_roots.add(key)
                allowed_roots.append(hc_res)
    if not allowed_roots or not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ValueError("访问被拒绝：路径不在已知构建任务、运行观察器或已检视工程目录内")

    suffix = resolved.suffix.lower()
    known_tcls = app_ctx.batch_jobs.known_tcl_paths()
    if suffix not in _ALLOWED_REPORT_EXTS and os.path.normcase(str(resolved)) not in known_tcls:
        raise ValueError(
            "安全策略仅允许预览 .rpt / .log / .txt 或任务生成的 Tcl 脚本"
            f"（收到 {suffix or '无扩展名'}）"
        )

    # 校验每一层目录都未通过链接逃逸白名单根
    matching_root = next(root for root in allowed_roots if resolved.is_relative_to(root))
    rel = resolved.relative_to(matching_root)
    cur = matching_root
    for part in rel.parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            raise ValueError("安全策略拒绝经由符号链接目录读取文件")

    size = resolved.stat().st_size
    read_tail = suffix == ".log"
    truncated_bytes = size > _MAX_REPORT_PREVIEW_BYTES
    if not truncated_bytes:
        raw = resolved.read_bytes()
    elif read_tail:
        with resolved.open("rb") as handle:
            handle.seek(max(0, size - _MAX_REPORT_PREVIEW_BYTES))
            raw = handle.read(_MAX_REPORT_PREVIEW_BYTES)
    else:
        with resolved.open("rb") as handle:
            raw = handle.read(_MAX_REPORT_PREVIEW_BYTES)

    text = _decode_utf8_or_fallback(
        raw,
        offset_nonzero=bool(truncated_bytes and read_tail),
        final=not truncated_bytes,
    ).lstrip("\ufeff")
    all_lines = text.splitlines()
    if truncated_bytes and read_tail and all_lines:
        all_lines = all_lines[1:]

    clamped = max(1, min(int(max_lines), 1500))
    total_lines = len(all_lines)
    if total_lines > clamped:
        if read_tail:
            selected = all_lines[-clamped:]
            start_line = total_lines - clamped + 1
        else:
            selected = all_lines[:clamped]
            start_line = 1
        truncated = True
    else:
        selected = all_lines
        start_line = 1
        truncated = truncated_bytes

    def _build_report_payload(
        lines_slice: list[str], first_line: int, is_trunc: bool
    ) -> dict[str, Any]:
        return {
            "path": str(resolved),
            "name": resolved.name,
            "kind": "log" if suffix == ".log" else ("tcl" if suffix == ".tcl" else "rpt"),
            "size_bytes": size,
            "total_lines": total_lines,
            "returned_lines": len(lines_slice),
            "start_line": first_line,
            "tail": read_tail,
            "truncated": is_trunc,
            "lines": [
                {"line": first_line + idx, "text": line}
                for idx, line in enumerate(lines_slice)
            ],
        }

    result = _build_report_payload(selected, start_line, truncated)
    if _json_byte_len(result) > _MAX_REPORT_RESPONSE_BYTES:
        truncated = True
        working = list(selected)
        while len(working) > 1 and _json_byte_len(result) > _MAX_REPORT_RESPONSE_BYTES:
            drop = max(1, len(working) // 3)
            if read_tail:
                working = working[drop:]
                start_line += drop
            else:
                working = working[:-drop]
            result = _build_report_payload(working, start_line, True)
        if len(working) == 1 and _json_byte_len(result) > _MAX_REPORT_RESPONSE_BYTES:
            single = working[0]
            while len(single) > 64 and _json_byte_len(result) > _MAX_REPORT_RESPONSE_BYTES:
                single = single[: len(single) // 2]
                result = _build_report_payload(
                    [f"{single} ... [line truncated]"], start_line, True
                )
    return result


def _allowed_folder_roots(app_ctx: AppContext) -> list[Path]:
    """收集允许在系统文件管理器中打开的白名单根目录（已知任务/工程根，拒绝链接逃逸）。"""
    monitor_snaps = app_ctx.run_monitors.snapshots()
    roots = list(app_ctx.batch_jobs.allowed_report_roots(monitor_snaps))
    shared_reg = getattr(app_ctx, "shared_registry", None)
    if shared_reg is not None:
        roots.extend(shared_reg.allowed_report_roots())

    expanded: list[Path] = []
    seen: set[str] = set()

    def _push(p: Path) -> None:
        if _is_link_or_junction(p) or not p.is_dir():
            return
        try:
            r = p.resolve(strict=True)
        except OSError:
            return
        if _is_link_or_junction(r) or not r.is_dir():
            return
        key = os.path.normcase(str(r))
        if key not in seen:
            seen.add(key)
            expanded.append(r)

    for root in roots:
        _push(root)
        # Allow opening project root (containing .xpr / Download / Vitis) when root is <PRJ>.runs
        if root.name.lower().endswith(".runs"):
            proj_stem = root.name[:-5]
            if (root.parent / f"{proj_stem}.xpr").is_file():
                _push(root.parent)
    # Explicitly allow known project root directories (parent of .xpr)
    for job in app_ctx.batch_jobs.list_jobs(limit=30):
        xp = str(job.get("xpr_path") or "").strip()
        if xp:
            _push(Path(xp).parent)
    for insp in app_ctx.batch_jobs.list_inspected():
        xp = str(insp.get("xpr_path") or "").strip()
        if xp:
            _push(Path(xp).parent)
    if shared_reg is not None:
        with contextlib.suppress(Exception):
            for rr in shared_reg.list_remote_runs(exclude_owner_pid=None):
                xp = str(rr.get("xpr_path") or "").strip()
                if xp:
                    _push(Path(xp).parent)
    for ext_r in _get_external_allowed_roots():
        _push(ext_r)
    return expanded


def _read_guarded_hier_utilization(
    app_ctx: AppContext,
    report_path: str,
    max_rows: int = 1200,
) -> dict[str, Any]:
    """白名单校验后有界读取并解析 report_utilization -hierarchical 报告。"""
    if not report_path or not isinstance(report_path, str) or "\x00" in report_path:
        raise ValueError("无效的分层资源报告路径")
    raw_path = Path(report_path.strip()).expanduser()
    if _is_link_or_junction(raw_path):
        raise ValueError("安全策略拒绝读取符号链接文件")
    resolved = raw_path.resolve(strict=True)
    if _is_link_or_junction(resolved) or not resolved.is_file():
        raise ValueError("目标不是可读普通文件")
    if resolved.suffix.lower() not in {".rpt", ".txt"}:
        raise ValueError("分层资源报告仅支持 .rpt / .txt 文件")

    allowed = _allowed_folder_roots(app_ctx)
    hcache = _hier_cache_dir()
    if hcache.is_dir():
        with contextlib.suppress(OSError):
            allowed.append(hcache.resolve(strict=True))
    matching = next((r for r in allowed if resolved.is_relative_to(r)), None)
    if matching is None:
        raise ValueError("访问被拒绝：报告路径不在已知工程、任务或缓存目录内")
    cur = matching
    for part in resolved.relative_to(matching).parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            raise ValueError("安全策略拒绝经由符号链接目录读取文件")

    raw = resolved.read_bytes()[:_MAX_HIER_RPT_BYTES]
    text = _decode_utf8_or_fallback(
        raw, offset_nonzero=False, final=len(raw) < _MAX_HIER_RPT_BYTES
    )
    rep = parse_hierarchical_utilization(text)
    if not rep.rows:
        raise ValueError(
            rep.parse_error or "该文件不含 report_utilization -hierarchical 模块层级表"
        )
    return {
        "path": str(resolved),
        "name": resolved.name,
        "hier": rep.to_dict(max_rows=max(20, min(int(max_rows), 2000))),
    }


def _resolve_vivado_for_dcp(dcp: Path) -> str:
    """Pick the Vivado installation matching the DCP's project .xpr version when possible."""
    target_ver = ""
    parent = dcp.parent
    for _ in range(3):
        if parent is None or not parent.is_dir():
            break
        xprs = sorted(
            p
            for p in parent.iterdir()
            if p.is_file() and not _is_link_or_junction(p) and p.suffix.lower() == ".xpr"
        )
        if len(xprs) == 1:
            with contextlib.suppress(Exception):
                cfg = parse_xpr(str(xprs[0]))
                if cfg.product_version:
                    target_ver = cfg.product_version.strip()
            break
        if parent.parent == parent:
            break
        parent = parent.parent

    if target_ver:
        with contextlib.suppress(Exception):
            installs = list_vivado_installations().get("installations") or []
            exact_std = [
                inst
                for inst in installs
                if inst.get("version_from_path") == target_ver and not inst.get("variant")
            ]
            if exact_std and exact_std[0].get("path"):
                return str(exact_std[0]["path"])
            any_match = [
                inst for inst in installs if inst.get("version_from_path") == target_ver
            ]
            if any_match and any_match[0].get("path"):
                return str(any_match[0]["path"])
    return find_vivado()


def _summarize_dcp_extract_error(stdout: str, stderr: str, vivado_bin: str) -> str:
    """Build a non-empty diagnostic summary from Vivado stdout + stderr on DCP extract failure."""
    chunks = [s.strip() for s in (stdout or "", stderr or "") if s and s.strip()]
    if not chunks:
        return f"Vivado 未输出任何诊断信息（可能缺少系统环境变量或启动器异常；bin={vivado_bin}）"
    combined = "\n".join(chunks)
    err_lines = [
        line.strip()
        for line in combined.splitlines()
        if line.strip().startswith(("ERROR:", "FATAL:", "CRITICAL WARNING:"))
    ]
    if err_lines:
        return " | ".join(err_lines[-4:])[:600]
    return combined[-600:]


def _extract_hier_from_dcp(app_ctx: AppContext, target_path: str) -> dict[str, Any]:
    """只读从 .dcp（或含 .dcp 的工程/.runs 目录）按需提取模块级资源报告并落盘缓存。"""
    if not target_path or not isinstance(target_path, str) or "\x00" in target_path:
        raise ValueError("无效的 DCP/工程路径")
    raw = Path(target_path.strip()).expanduser()
    if _is_link_or_junction(raw):
        raise ValueError("安全策略拒绝读取符号链接路径")
    resolved = raw.resolve(strict=True)
    if _is_link_or_junction(resolved):
        raise ValueError("安全策略拒绝读取符号链接目标")

    allowed = _allowed_folder_roots(app_ctx)
    matching = next((r for r in allowed if resolved.is_relative_to(r)), None)
    if matching is None:
        raise ValueError("访问被拒绝：目标不在已知构建任务或工程目录内")
    cur = matching
    for part in resolved.relative_to(matching).parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            raise ValueError("安全策略拒绝经由符号链接目录访问")

    dcp: Path | None = None
    if resolved.is_file():
        if resolved.suffix.lower() != ".dcp":
            raise ValueError(f"目标文件不是 .dcp 检查点: {resolved.name}")
        dcp = resolved
    elif resolved.is_dir():
        cands = [resolved, resolved / "impl_1", resolved / "synth_1"]
        found = _find_best_dcp_for_dirs(cands)
        dcp = Path(found) if found else None
    if dcp is None or not dcp.is_file():
        raise FileNotFoundError("未找到可用的 .dcp 检查点（请先完成综合或实现）")

    cache_dir = _hier_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_rpt = _hier_cache_path_for_dcp(dcp)
    from_cache = cache_rpt.is_file() and cache_rpt.stat().st_size > 0
    if not from_cache:
        vivado_bin = _resolve_vivado_for_dcp(dcp)
        cache_tcl = to_tcl_path(str(cache_rpt))
        tcl_lines = [
            f"open_checkpoint -quiet {to_tcl_path(str(dcp))}",
            f"report_utilization -hierarchical -hierarchical_depth 6 -file {cache_tcl}",
            "close_design",
            "exit",
            "",
        ]
        with tempfile.TemporaryDirectory(prefix="vmcp_hier_") as td:
            tcl_file = Path(td) / "extract_hier.tcl"
            tcl_file.write_text("\n".join(tcl_lines), encoding="utf-8")
            cmd = [
                vivado_bin,
                "-mode",
                "batch",
                "-nolog",
                "-nojournal",
                "-notrace",
                "-source",
                str(tcl_file),
            ]
            run_kwargs: dict[str, Any] = {
                "cwd": td,
                "stdin": subprocess.DEVNULL,
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 110,
                "check": False,
                "env": sanitize_vivado_child_env(),
            }
            if sys.platform == "win32":
                no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if no_win:
                    run_kwargs["creationflags"] = no_win
            proc = subprocess.run(cmd, **run_kwargs)
            if proc.returncode != 0 or not cache_rpt.is_file() or cache_rpt.stat().st_size == 0:
                tail = _summarize_dcp_extract_error(
                    proc.stdout or "", proc.stderr or "", vivado_bin
                )
                raise RuntimeError(
                    f"从 {dcp.name} 提取模块级资源失败 (rc={proc.returncode}): {tail}"
                )

    text = cache_rpt.read_bytes()[:_MAX_HIER_RPT_BYTES].decode("utf-8-sig", errors="replace")
    rep = parse_hierarchical_utilization(text)
    if not rep.rows:
        raise RuntimeError(rep.parse_error or "提取完成但未解析出模块层级数据")
    return {
        "path": str(cache_rpt.resolve()),
        "name": f"{dcp.stem} (模块资源)",
        "dcp_path": str(dcp.resolve()),
        "from_cache": from_cache,
        "hier": rep.to_dict(max_rows=1200),
    }


def _open_guarded_folder(app_ctx: AppContext, target_path: str) -> dict[str, Any]:
    """白名单校验后在系统文件管理器中打开目录或定位交付文件。"""
    if not target_path or not isinstance(target_path, str) or "\x00" in target_path:
        raise ValueError("无效的目录路径")
    raw = Path(target_path.strip()).expanduser()
    if _is_link_or_junction(raw):
        raise ValueError("安全策略拒绝打开符号链接或联接路径")
    resolved = raw.resolve(strict=True)
    if _is_link_or_junction(resolved):
        raise ValueError("安全策略拒绝打开符号链接目标")

    allowed = _allowed_folder_roots(app_ctx)
    matching = next((r for r in allowed if resolved.is_relative_to(r)), None)
    if matching is None:
        raise ValueError("访问被拒绝：路径不在已知构建任务或工程目录内")
    cur = matching
    for part in resolved.relative_to(matching).parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            raise ValueError("安全策略拒绝经由符号链接目录打开路径")

    is_file = resolved.is_file()
    if sys.platform == "win32":
        if is_file:
            subprocess.Popen(["explorer", f"/select,{resolved}"])
        else:
            subprocess.Popen(["explorer", str(resolved)])
    elif sys.platform == "darwin":
        cmd = ["open", "-R", str(resolved)] if is_file else ["open", str(resolved)]
        subprocess.Popen(cmd)
    else:
        open_dir = resolved.parent if is_file else resolved
        subprocess.Popen(["xdg-open", str(open_dir)])
    return {"opened": str(resolved), "is_file": is_file}


async def execute_console_action(
    app_ctx: AppContext,
    *,
    action: str,
    path: str | None = None,
    job_id: str | None = None,
    report_path: str | None = None,
    max_lines: int = 300,
    pid: int | None = None,
    force: bool = False,
    host: str | None = None,
    handle: str | None = None,
    target: str | None = None,
    reference: str | None = None,
    jobs: int | None = None,
    goal: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """执行控制台交互操作并返回 ``(text_summary, structured_payload)``。"""
    act = (action or "").strip()
    if act in {
        "inspect_path",
        "remove_inspected",
        "extract_hier_utilization",
        "cancel_job",
        "clear_finished",
        "kill_process",
        "kill_all_orphans",
        "cleanup_stale_registry",
        "remote_probe",
        "remote_submit",
        "remote_refresh",
        "remote_fetch",
    }:
        invalidate_console_caches()
    if act == "inspect_path":
        if not path or not path.strip():
            raise ValueError("inspect_path 操作需要传入 path")
        entry = await asyncio.to_thread(
            app_ctx.batch_jobs.inspect_and_remember, path.strip()
        )
        state, _, _ = await collect_console_state(app_ctx)
        state["selected_inspected_path"] = entry["target_path"]
        return "inspected", {"action": act, "inspected": entry, "state": state}

    if act == "remove_inspected":
        if not path or not path.strip():
            raise ValueError("remove_inspected 操作需要传入 path")
        removed = app_ctx.batch_jobs.remove_inspected(path.strip())
        state, _, _ = await collect_console_state(app_ctx)
        return "removed", {"action": act, "removed": removed, "state": state}

    if act == "read_report":
        if not report_path or not report_path.strip():
            raise ValueError("read_report 操作需要传入 report_path")
        preview = await asyncio.to_thread(
            _read_guarded_report, app_ctx, report_path.strip(), max_lines
        )
        return f"read {preview['name']}", {"action": act, "report": preview}

    if act == "read_hier_utilization":
        if not report_path or not report_path.strip():
            raise ValueError("read_hier_utilization 操作需要传入 report_path")
        hier_limit = max_lines if (max_lines and max_lines != 300) else 1200
        res = await asyncio.to_thread(
            _read_guarded_hier_utilization, app_ctx, report_path.strip(), hier_limit
        )
        return f"hier {res['name']}", {"action": act, **res}

    if act == "extract_hier_utilization":
        if not path or not path.strip():
            raise ValueError("extract_hier_utilization 操作需要传入 path")
        res = await asyncio.to_thread(_extract_hier_from_dcp, app_ctx, path.strip())
        return f"extracted {res['name']}", {"action": act, **res}

    if act == "open_folder":
        if not path or not path.strip():
            raise ValueError("open_folder 操作需要传入 path")
        opened = await asyncio.to_thread(_open_guarded_folder, app_ctx, path.strip())
        return f"opened {opened['opened']}", {"action": act, **opened}

    if act == "cancel_job":
        if not job_id or not job_id.strip():
            raise ValueError("cancel_job 操作需要传入 job_id")
        job = await app_ctx.batch_jobs.cancel_job(job_id.strip())
        state, _, _ = await collect_console_state(app_ctx)
        return f"cancelled {job.job_id}", {
            "action": act,
            "job": job.to_dict(),
            "state": state,
        }

    if act == "clear_finished":
        cleared = app_ctx.batch_jobs.clear_finished()
        state, _, _ = await collect_console_state(app_ctx)
        return f"cleared {cleared}", {
            "action": act,
            "cleared": cleared,
            "state": state,
        }

    if act == "ensure_local_web":
        info = await ensure_console_http(app_ctx, open_browser=False)
        return f"local web {info['url']}", {
            "action": act,
            "url": info["url"],
            "local_web": info,
        }

    if act == "open_local_browser":
        info = await ensure_console_http(app_ctx, open_browser=True, job_id=job_id)
        return f"opened {info['url']}", {
            "action": act,
            "url": info["url"],
            "local_web": info,
        }

    if act == "open_companion_console":
        target_url = (path or "").strip() or "http://127.0.0.1:18766/"
        parsed = urlsplit(target_url)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
            raise ValueError("仅允许打开本机 127.0.0.1 配套控制台地址")
        profile = "otter-vitis" if parsed.port == 18766 else f"otter-console-{parsed.port}"
        await asyncio.to_thread(open_console_app_window, target_url, profile_name=profile)
        return f"opened {target_url}", {
            "action": act,
            "url": target_url,
        }

    if act == "kill_process":
        if pid is None or type(pid) is not int or pid < 1:
            raise ValueError("kill_process 操作需要传入正整数 pid")
        res = await asyncio.to_thread(kill_eda_process, pid)
        state, _, _ = await collect_console_state(app_ctx)
        return str(res.get("message") or f"killed {pid}"), {
            "action": act,
            "ok": bool(res.get("ok", True)),
            "pid": res.get("pid", pid),
            "name": res.get("name", ""),
            "message": res.get("message", ""),
            "state": state,
        }

    if act == "kill_all_orphans":
        sessions = []
        with contextlib.suppress(Exception):
            sessions = await app_ctx.session_manager.list_sessions(probe_external=False)
        batch_jobs = await asyncio.to_thread(app_ctx.batch_jobs.list_jobs, limit=30)
        shared_reg = getattr(app_ctx, "shared_registry", None)
        remote_runs = (
            await asyncio.to_thread(shared_reg.list_remote_runs, os.getpid())
            if shared_reg is not None
            else []
        )
        known_pids, has_attached_gui = _build_known_eda_pids(
            sessions, batch_jobs, remote_runs, detect_client_source()
        )
        fresh_tel = await asyncio.to_thread(
            collect_system_telemetry, known_pids, has_attached_gui=has_attached_gui
        )
        orphans = [
            p
            for p in (fresh_tel.get("eda_processes") or [])
            if isinstance(p, dict) and p.get("is_orphan") and p.get("killable") is not False
        ]
        killed_list: list[dict[str, Any]] = []
        failed_list: list[dict[str, Any]] = []
        reclaimed_mb = 0.0
        for proc in orphans:
            p_pid = int(proc.get("pid") or 0)
            if p_pid <= 0:
                continue
            try:
                res = await asyncio.to_thread(kill_eda_process, p_pid)
                killed_list.append(res)
                reclaimed_mb += float(proc.get("rss_mb") or 0.0)
            except Exception as exc:
                failed_list.append({"pid": p_pid, "name": proc.get("name", ""), "error": str(exc)})
        invalidate_console_caches()
        state, _, _ = await collect_console_state(app_ctx)
        if killed_list:
            msg = (
                f"已清理 {len(killed_list)} 个残留进程"
                + (f"（释放约 {round(reclaimed_mb)} MB 内存）" if reclaimed_mb >= 1.0 else "")
                + (f"，{len(failed_list)} 个失败" if failed_list else "")
            )
        else:
            msg = "当前没有需要清理的残留 EDA 进程"
        return msg, {
            "action": act,
            "ok": not failed_list,
            "killed": killed_list,
            "failed": failed_list,
            "reclaimed_mb": round(reclaimed_mb, 1),
            "message": msg,
            "state": state,
        }

    if act == "cleanup_stale_registry":
        shared_reg = getattr(app_ctx, "shared_registry", None)
        removed = (
            await asyncio.to_thread(shared_reg.cleanup_stale)
            if shared_reg is not None
            else 0
        )
        state, _, _ = await collect_console_state(app_ctx)
        return f"cleaned {removed} stale entries", {
            "action": act,
            "ok": True,
            "removed_entries": removed,
            "state": state,
        }

    if act == "reload_backend":
        busy, busy_reason = compute_worker_busy_state(app_ctx)
        if is_standalone_console_mode():
            if busy and not force:
                return f"活跃任务中暂缓重启：{busy_reason}", {
                    "action": act,
                    "requested": False,
                    "deferred": True,
                    "standalone": True,
                    "busy": True,
                    "busy_reason": busy_reason,
                    "message": f"当前存在活跃任务（{busy_reason}），暂缓重启独立控制台。",
                }
            srv = getattr(app_ctx, "console_http", None)
            cur_port = preferred_console_port()
            if srv is not None and getattr(srv, "url", ""):
                p_val = urlsplit(srv.url).port
                if isinstance(p_val, int) and p_val > 0:
                    cur_port = p_val
            spawn_standalone_console_hub(cur_port, wait_port=True, wait_ready_sec=0.0)

            def _exit_soon() -> None:
                with contextlib.suppress(Exception):
                    if srv is not None:
                        srv.close()
                os._exit(0)

            timer = threading.Timer(0.35, _exit_soon)
            timer.daemon = True
            timer.start()
            msg = "独立常驻控制台正在重启以加载新版代码，页面将在 1~2 秒内自动恢复连接。"
            return msg, {
                "action": act,
                "requested": True,
                "standalone": True,
                "busy": False,
                "message": msg,
            }
        res = request_backend_reload(
            busy=busy, busy_reason=busy_reason, force=bool(force)
        )
        return str(res.get("message") or "reload requested"), {
            "action": act,
            **res,
        }

    remote_store = app_ctx.batch_jobs.jobs_dir.parent / "remote_builds.json"
    if act == "remote_probe":
        if not host or not host.strip():
            raise ValueError("remote_probe 操作需要传入 host")
        res = await asyncio.to_thread(probe_remote_host, host.strip())
        state, _, _ = await collect_console_state(app_ctx)
        msg = (
            f"主机 {res['host']} 在线（剩余 {res.get('disk_free_gib')} GiB）"
            if res.get("ok")
            else f"主机 {res['host']} 探测失败：{res.get('error') or '不可达'}"
        )
        return msg, {"action": act, "probe": res, "message": msg, "state": state}

    if act == "remote_submit":
        if not host or not host.strip() or not path or not path.strip():
            raise ValueError("remote_submit 操作需要传入 host 和 path（工程目录或 .xpr）")
        res = await asyncio.to_thread(
            submit_remote_xpr_build,
            host.strip(),
            path.strip(),
            target=target or "bitstream",
            reference=reference,
            jobs=jobs,
            goal=goal or "",
            store_path=remote_store,
        )
        if not res.get("ok"):
            pf_errs = (res.get("preflight") or {}).get("errors") or []
            detail = pf_errs[0].get("msg") if pf_errs and isinstance(pf_errs[0], dict) else ""
            err_msg = (
                res.get("error")
                or (f"本地预检拦截：{detail}" if detail else res.get("status"))
                or "远程预检或提交未通过"
            )
            raise ValueError(str(err_msg))
        state, _, _ = await collect_console_state(app_ctx)
        state["selected_job_id"] = f"remote:{res['handle']}"
        msg = f"已提交至 Linux 主机 {res['host']}：{res['handle']}"
        return msg, {"action": act, "submission": res, "message": msg, "state": state}

    if act == "remote_refresh":
        if handle and handle.strip():
            res = await asyncio.to_thread(
                refresh_remote_build,
                handle.strip(),
                include_logs=True,
                tail_lines=40,
                store_path=remote_store,
            )
            state, _, _ = await collect_console_state(app_ctx)
            msg = f"远端状态 {res.get('state', 'UNKNOWN')} · {res.get('current_phase', '')}"
            return msg, {"action": act, "remote": res, "message": msg, "state": state}
        if host and host.strip():
            res = await asyncio.to_thread(
                sync_host_remote_builds, host.strip(), store_path=remote_store
            )
            state, _, _ = await collect_console_state(app_ctx)
            msg = f"已从 {host.strip()} 同步 {res.get('synced', 0)} 条远端构建记录"
            return msg, {"action": act, "sync": res, "message": msg, "state": state}
        raise ValueError("remote_refresh 操作需要传入 handle 或 host")

    if act == "remote_fetch":
        if not handle or not handle.strip():
            raise ValueError("remote_fetch 操作需要传入 handle")
        res = await asyncio.to_thread(
            fetch_remote_artifacts,
            handle.strip(),
            output_dir=path,
            store_path=remote_store,
        )
        state, _, _ = await collect_console_state(app_ctx)
        msg = f"已取回 {res.get('artifact_count', 0)} 个产物至 {res.get('fetched_dir', '')}"
        return msg, {"action": act, "fetch": res, "message": msg, "state": state}

    if act == "remote_logs":
        if not handle or not handle.strip():
            raise ValueError("remote_logs 操作需要传入 handle")
        res = await asyncio.to_thread(
            read_remote_build_logs,
            handle.strip(),
            tail_lines=max(20, min(int(max_lines or 80), 300)),
        )
        return f"logs {res['handle']}", {
            "action": act,
            "report": {
                "name": f"{res['host']} · vivado-driver.log",
                "path": res["handle"],
                "text": res["text"],
                "total_lines": res["tail_lines"],
                "shown_lines": res["tail_lines"],
                "truncated": False,
            },
        }

    raise ValueError(f"不支持的控制台操作: {act!r}")


@mcp.tool(
    name="open_vivado_console",
    title="Vivado 控制台",
)
async def open_vivado_console(
    inspect_path: str | None = None,
    job_id: str | None = None,
    open_browser: bool = False,
    ctx: Context = None,
) -> CallToolResult:
    """启动或复用独立常驻 Vivado Web 控制台（127.0.0.1:18765，Runs/Batch/内存/残留与 .xpr 检视）；
    传 open_browser=True 直接在默认浏览器打开。"""
    app_ctx = get_app_context(ctx)
    local_web_err = ""
    try:
        await ensure_console_http(app_ctx, open_browser=False)
    except OSError as exc:
        if open_browser:
            raise
        logger.warning("静默启动本机控制台 HTTP 服务失败: %s", exc)
        local_web_err = str(exc)

    state, inspected_entry, inspect_error = await collect_console_state(
        app_ctx, inspect_path=inspect_path
    )
    if local_web_err and not state.get("local_web", {}).get("running"):
        state["local_web"] = {
            "running": False,
            "url": "",
            "host_port": "",
            "preferred_port": preferred_console_port(),
            "shared_hub": False,
            "error": local_web_err,
        }
    if job_id:
        state["selected_job_id"] = job_id
    if inspected_entry is not None:
        state["selected_inspected_path"] = inspected_entry["target_path"]
    if inspect_error:
        state["inspect_error"] = inspect_error

    if app_ctx.console_http is not None:
        app_ctx.console_http.set_selection(
            job_id=job_id,
            inspected_path=inspected_entry["target_path"] if inspected_entry else None,
        )

    local_url = state.get("local_web", {}).get("url", "")
    if local_url:
        state["url"] = local_url
        if open_browser:
            launch_url = (
                f"{local_url.rstrip('/')}/?job={quote(job_id.strip(), safe='')}"
                if isinstance(job_id, str) and job_id.strip()
                else local_url
            )
            try:
                await asyncio.to_thread(open_console_app_window, launch_url)
            except Exception as exc:
                logger.warning("自动打开控制台窗口失败: %s", exc)

    state = _shrink_payload(state)

    running_jobs = sum(1 for j in state["batch_jobs"] if j.get("status") == "running")
    summary_text = (
        f"已打开 Vivado 控制台：运行观察 {len(state['run_monitors'])} 项，"
        f"Batch/OOC 任务 {len(state['batch_jobs'])} 项（运行中 {running_jobs}），"
        f"离线检视 {len(state['inspected_targets'])} 项，活跃会话 {len(state['sessions'])} 个。"
    )
    if local_url:
        prefix = "本地浏览器地址" if open_browser else "本机服务地址"
        summary_text += f" {prefix}: {local_url}"
    if inspect_error:
        summary_text += f" [检视失败: {inspect_error}]"

    return CallToolResult(
        content=[TextContent(type="text", text=summary_text)],
        structuredContent=state,
    )


@mcp.tool(meta={"ui": {"visibility": ["app"]}})
async def vivado_console_state(
    inspect_path: str | None = None,
    ctx: Context = None,
) -> CallToolResult:
    """App-only：刷新并返回 Vivado 控制台完整聚合状态（对模型隐藏，零上下文开销）。"""
    app_ctx = get_app_context(ctx)
    state, inspected_entry, inspect_error = await collect_console_state(
        app_ctx, inspect_path=inspect_path
    )
    if inspected_entry is not None:
        state["selected_inspected_path"] = inspected_entry["target_path"]
    if inspect_error:
        state["inspect_error"] = inspect_error
    state = _shrink_payload(state)
    return CallToolResult(
        content=[TextContent(type="text", text="ok")],
        structuredContent=state,
        isError=bool(inspect_error),
    )


@mcp.tool(meta={"ui": {"visibility": ["app"]}})
async def vivado_console_action(
    action: str,
    path: str | None = None,
    job_id: str | None = None,
    report_path: str | None = None,
    max_lines: int = 300,
    pid: int | None = None,
    force: bool = False,
    extra: dict[str, Any] | None = None,
    ctx: Context = None,
) -> CallToolResult:
    """App-only：执行控制台操作。"""
    app_ctx = get_app_context(ctx)
    ex = dict(extra or {})
    try:
        summary, structured = await execute_console_action(
            app_ctx,
            action=action,
            path=path,
            job_id=job_id,
            report_path=report_path,
            max_lines=max_lines,
            pid=pid,
            force=force,
            host=ex.get("host"),
            handle=ex.get("handle"),
            target=ex.get("target"),
            reference=ex.get("reference"),
            jobs=ex.get("jobs"),
            goal=ex.get("goal"),
        )
        return CallToolResult(
            content=[TextContent(type="text", text=summary)],
            structuredContent=structured,
        )
    except KeyError:
        return CallToolResult(
            content=[TextContent(type="text", text=f"未找到任务: {job_id}")],
            structuredContent={"error": f"未找到任务: {job_id}"},
            isError=True,
        )
    except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        return CallToolResult(
            content=[TextContent(type="text", text=str(exc))],
            structuredContent={"error": str(exc)},
            isError=True,
        )

"""VIV-3: 不启动 Vivado 的工程写入前预检（秒级，纯 Python + 可选 node RTL lint）。

在 ``run_batch_tcl``（含 ``xpr_build``）与 ``vivado-mcp run-batch`` 启动前调用，也可单独
``vivado-mcp preflight --xpr X`` / MCP ``preflight_xpr``：

- 文件清单：DesignSrcs/Constrs/XCI/BD 缺失、BD_wrapper 重复登记、顶层模块在源码中找不到；
- BD/IP 过期：.bd/.xci 比生成物或 OOC run DCP 新 → 列出将重综的 OOC run（附上次耗时）；
- RTL lint：发现同级 ``otter-rtl-coding`` 且有 node 时跑 ``eda-compat``（ifdef 配对/重复声明）；
- 非 ASCII 路径、增量 DCP 已引用但缺失。

输出 < 2 KB 紧凑 JSON：``errors`` 默认阻断启动（``skip_preflight`` / ``--no-preflight`` 越过），
``warnings`` 随启动结果返回。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from vivado_mcp.analysis.xpr_parser import XprConfig, _expand_all_macros, parse_xpr

MAX_BYTES = 2000
_HDL_EXTS = (".v", ".sv", ".vhd", ".vhdl")
_LINT_EXTS = (".v", ".sv")
_NETLIST_EXTS = (".edf", ".edif", ".edn", ".ngc", ".dcp")
_MAX_READ = 4 * 1024 * 1024
_LINT_TIMEOUT = 20.0


def _fs(path: str) -> Path:
    return Path(path.replace("/", os.sep))


def _resolve(raw: str, cfg: XprConfig) -> Path | None:
    """展开 .xpr 路径宏；含无法离线确定的宏时返回 None（不报缺失）。"""
    path = _expand_all_macros(raw.strip(), cfg.macros)
    if path.startswith(("$", "%")):
        return None
    p = _fs(path)
    if not p.is_absolute():
        p = _fs(cfg.project_dir) / p
    return p


def _mtime(p: Path) -> float | None:
    try:
        return p.stat().st_mtime
    except OSError:
        return None


def _short(p: Path | str, root: str) -> str:
    text = str(p).replace("\\", "/")
    base = root.replace("\\", "/").rstrip("/")
    parent = base.rsplit("/", 1)[0] if "/" in base else base
    for pre in (base, parent):
        if pre and text.lower().startswith(pre.lower() + "/"):
            return text[len(pre) + 1:]
    return text


def _rtl_coding_cli() -> Path | None:
    env = os.environ.get("OTTER_RTL_CODING_ROOT", "").strip()
    roots = [Path(env)] if env else []
    roots.append(Path(__file__).resolve().parents[3] / "otter-rtl-coding")
    for root in roots:
        cli = root / "src" / "cli" / "index.js"
        if cli.is_file():
            return cli
    return None


def _run_lint(files: list[Path]) -> tuple[str, list[dict[str, Any]]]:
    """调用 otter-rtl-coding eda-compat；返回 (状态, 错误级诊断)。不可用时优雅跳过。"""
    if not files:
        return "skipped:no_verilog", []
    cli = _rtl_coding_cli()
    node = shutil.which("node")
    if cli is None or not node:
        return "skipped:" + ("no_otter_rtl_coding" if cli is None else "no_node"), []
    found: list[dict[str, Any]] = []
    chunks: list[list[str]] = [[]]
    size = 0
    for f in files:
        s = str(f)
        if size + len(s) > 20000 and chunks[-1]:
            chunks.append([])
            size = 0
        chunks[-1].append(s)
        size += len(s) + 1
    deadline = time.monotonic() + _LINT_TIMEOUT
    for chunk in chunks:
        remain = deadline - time.monotonic()
        if remain <= 0:
            return "partial:timeout", found
        try:
            proc = subprocess.run(
                [node, str(cli), "eda-compat", "--profile", "vivado", "--json", *chunk],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=remain,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"skipped:{type(exc).__name__}", found
        try:
            payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return "skipped:bad_output", found
        results = payload.get("results") or ([payload] if "diagnostics" in payload else [])
        for res in results:
            for d in res.get("diagnostics") or []:
                if d.get("severity") == "error":
                    found.append({"file": res.get("file", ""), **d})
    return f"ran:{len(files)}", found


_TOP_RE_CACHE: dict[str, re.Pattern[str]] = {}
_ELAPSED_RE = re.compile(r"elapsed\s*=\s*(\d+):(\d+):(\d+)")
_GEN_IP_RE = re.compile(
    r"\.(?:gen|ip_user_files)[/\\]|\.srcs[/\\][^/\\]+[/\\](?:bd|ip)[/\\]",
    re.IGNORECASE,
)
_BD_IP_PATH_RE = re.compile(r"[/\\]bd[/\\]([^/\\]+)[/\\]ip[/\\]", re.IGNORECASE)


def _top_pattern(top: str) -> re.Pattern[str]:
    pat = _TOP_RE_CACHE.get(top)
    if pat is None:
        name = re.escape(top)
        pat = re.compile(
            rf"(?im)^[ \t]*(?:\(\*.*?\*\)[ \t]*)*"
            rf"(?:(?:macro)?module|interface|program)\s+(?:(?:automatic|static)\s+)?{name}\b"
            rf"|^[ \t]*entity\s+{name}\s+is\b"
        )
        _TOP_RE_CACHE[top] = pat
    return pat


def _out_dirs(src_dir: Path) -> list[Path]:
    """IP/BD 生成物目录：旧版在 .srcs 原地，2020.x+ 在同构 .gen 下。"""
    dirs = [src_dir]
    parts = list(src_dir.parts)
    for i, seg in enumerate(parts):
        if seg.lower().endswith(".srcs"):
            parts[i] = seg[: -len(".srcs")] + ".gen"
            dirs.append(Path(*parts))
            break
    return dirs


def _run_seconds(run_dir: Path) -> int | None:
    begin = _mtime(run_dir / ".vivado.begin.rst")
    end = _mtime(run_dir / ".vivado.end.rst")
    if begin is not None and end is not None and end >= begin:
        return int(end - begin)
    log = run_dir / "runme.log"
    try:
        with open(log, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 4096))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    matches = _ELAPSED_RE.findall(tail)
    if not matches:
        return None
    h, m, s = (int(v) for v in matches[-1])
    return h * 3600 + m * 60 + s


def _first_param_val(params: dict[str, Any], key: str) -> str:
    raw = params.get(key)
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        return str(raw[0].get("value") or "").strip()
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _check_locked_ips(
    bd_files: list[Path],
    xci_by_stem: dict[str, Path],
    cfg: XprConfig,
) -> list[tuple[str, str]]:
    """纯离线扫描 .bd/.xci 元数据，提前发现会导致 Vivado 锁定 IP 且静默跳过 .gen/ 刷新的风险。"""
    findings: list[tuple[str, str]] = []
    proj_ver = (cfg.product_version or "").strip()
    proj_part = (cfg.part or "").strip().lower()

    for bd in bd_files:
        try:
            with open(bd, "rb") as fh:
                raw = fh.read(_MAX_READ)
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        design_info = (
            (data.get("design") or {}).get("design_info")
            if isinstance(data, dict)
            else None
        )
        if isinstance(design_info, dict):
            bd_ver = str(design_info.get("tool_version") or "").strip()
            if proj_ver and bd_ver and bd_ver != proj_ver:
                findings.append(
                    (
                        "bd_version_mismatch",
                        f"{bd.name} 工具版本({bd_ver})与工程({proj_ver})不一致，"
                        "部分 BD IP 可能处于 locked 状态；"
                        "建议执行 report_ip_status / upgrade_ip 后重新 generate_target",
                    )
                )

    locked_items: list[str] = []
    for stem, xci_p in sorted(xci_by_stem.items()):
        try:
            with open(xci_p, "rb") as fh:
                raw = fh.read(512 * 1024)
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        inst = data.get("ip_inst") if isinstance(data, dict) else None
        if not isinstance(inst, dict):
            continue
        params = inst.get("parameters") or {}
        if not isinstance(params, dict):
            continue
        rt = params.get("runtime_parameters") or {}
        pp = params.get("project_parameters") or {}
        if not isinstance(rt, dict):
            rt = {}
        if not isinstance(pp, dict):
            pp = {}
        reasons: list[str] = []
        managed = _first_param_val(rt, "MANAGED").upper()
        if managed == "FALSE":
            reasons.append("MANAGED=FALSE")
        sw_ver = _first_param_val(rt, "SWVERSION")
        if proj_ver and sw_ver and sw_ver != proj_ver:
            reasons.append(f"SWVERSION={sw_ver}!={proj_ver}")
        dev = _first_param_val(pp, "DEVICE")
        pkg = _first_param_val(pp, "PACKAGE")
        spd = _first_param_val(pp, "SPEEDGRADE")
        if proj_part and dev and pkg and spd:
            xci_part = f"{dev}{pkg}{spd}".lower()
            if xci_part != proj_part:
                reasons.append(f"part={xci_part}!={proj_part}")
        if reasons:
            ip_label = str(inst.get("xci_name") or stem)
            locked_items.append(f"{ip_label}({','.join(reasons)})")

    if locked_items:
        sample = ", ".join(locked_items[:3])
        more = f" 等共 {len(locked_items)} 个" if len(locked_items) > 3 else ""
        findings.append(
            (
                "ip_locked_risk",
                f"检测到疑似 locked IP（{sample}{more}），可能导致 .gen/ 静默未刷新；"
                "建议先执行 report_ip_status / upgrade_ip 再 generate_target",
            )
        )
    return findings


def _xpr_runs(xpr: str) -> list[dict[str, str]]:
    """轻量重读 Run 元素属性（IncrementalCheckpoint 等 parse_xpr 不保留的字段）。"""
    out: list[dict[str, str]] = []
    with contextlib.suppress(ET.ParseError, OSError):
        for run in ET.parse(xpr).getroot().findall("./Runs/Run"):
            attrs = dict(run.attrib)
            for opt in run.findall("./Option"):
                if opt.get("Name") in {"IncrementalCheckpoint", "AutoIncrementalCheckpoint"}:
                    attrs.setdefault(opt.get("Name", ""), opt.get("Val", ""))
            out.append(attrs)
    return out


def run_preflight(
    xpr: str | Path, *, start: str | None = None, lint: bool = True
) -> dict[str, Any]:
    """对 .xpr 做启动前预检，返回紧凑 dict（``ok``/``errors``/``warnings``/``ooc_resynth``）。"""
    t0 = time.monotonic()
    xpr_s = str(xpr).strip().strip('"')
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    def err(code: str, msg: str) -> None:
        errors.append({"code": code, "msg": msg})

    def warn(code: str, msg: str) -> None:
        warnings.append({"code": code, "msg": msg})

    try:
        cfg = parse_xpr(xpr_s)
    except (OSError, ValueError) as exc:
        err("xpr_unreadable", str(exc))
        return _finish({"ok": False, "xpr": xpr_s, "errors": errors, "warnings": warnings}, t0)

    root = cfg.project_dir
    proj_stem = Path(xpr_s).stem
    cfg.macros.setdefault("$PGENDIR", f"{root}/{proj_stem}.gen")
    if not os.path.abspath(xpr_s).isascii():
        err("non_ascii_path", f".xpr 路径含非 ASCII 字符（Vivado batch 不可靠）: {xpr_s}")

    # ---- 文件清单 ----
    hdl_files: list[Path] = []
    has_netlist = False
    non_ascii: list[str] = []
    bd_files: list[Path] = []
    xci_by_stem: dict[str, Path] = {}
    xci_parent_bd: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    for f in cfg.files:
        p = _resolve(f.path_raw, cfg)
        if p is None:
            continue
        key = (f.fileset_name, os.path.normcase(str(p)))
        if key in seen:
            continue
        seen.add(key)
        low = str(p).lower()
        sim_only = bool(f.used_in) and not ({"synthesis", "implementation"} & set(f.used_in))
        if not str(p).isascii():
            non_ascii.append(_short(p, root))
        exists = p.is_file()
        req = (f.fileset_type in {"DesignSrcs", "Constrs", "BlockSrcs"} or f.is_ip) and not sim_only
        if req:
            if not exists:
                err("missing_file", f"{f.fileset_name}: {_short(p, root)}")
                continue
        elif not exists:
            warn("missing_file", f"{f.fileset_name}: {_short(p, root)}")
            continue
        if low.endswith(".bd"):
            bd_files.append(p)
        elif low.endswith(".xci"):
            stem = p.stem.lower()
            xci_by_stem.setdefault(stem, p)
            mbd = _BD_IP_PATH_RE.search(str(p))
            if mbd:
                xci_parent_bd.setdefault(stem, mbd.group(1).lower())
        if f.fileset_type == "DesignSrcs" and not sim_only:
            if low.endswith(_HDL_EXTS):
                hdl_files.append(p)
            elif low.endswith(_NETLIST_EXTS):
                has_netlist = True
    if non_ascii:
        warn("non_ascii_path", f"{len(non_ascii)} 个源文件路径含非 ASCII: {non_ascii[0]}")

    for dup in cfg.duplicate_design_srcs:
        paths = ", ".join(str(x) for x in list(dup.get("paths") or [])[:2])
        if dup.get("kind") == "duplicate_in_xpr" and dup.get("is_bd_wrapper"):
            err("duplicate_source", f"BD wrapper 重复登记 {dup.get('filename')}: {paths}")
        else:
            warn("duplicate_source", f"{dup.get('kind')} {dup.get('filename')}: {paths}")

    # ---- 顶层模块 ----
    top = cfg.top
    if not top:
        warn("no_top", "DesignSrcs 未设置 TopModule（Vivado 将自动推断）")
    else:
        bd_stems = {p.stem.lower() for p in bd_files}
        found_top = top.lower().removesuffix("_wrapper") in bd_stems or top.lower() in xci_by_stem
        if not found_top:
            pat = _top_pattern(top)
            for p in hdl_files:
                try:
                    with open(p, "rb") as fh:
                        text = fh.read(_MAX_READ).decode("utf-8", errors="replace")
                except OSError:
                    continue
                if pat.search(text):
                    found_top = True
                    break
        if not found_top:
            if has_netlist:
                warn("top_not_found", f"顶层 {top} 不在 HDL 源中（可能来自网表）")
            else:
                err("top_not_found", f"顶层 {top} 未在任何 DesignSrcs HDL 中声明")

    # ---- BD / IP 过期与 OOC 重综 ----
    runs_dir = _fs(cfg.macros.get("$PRUNDIR", ""))
    stale_runs: list[dict[str, Any]] = []
    bd_by_stem = {bd.stem.lower(): bd for bd in bd_files}
    bd_unfresh: dict[str, float] = {}
    for bd in bd_files:
        bd_m = _mtime(bd) or 0.0
        bd_stem = bd.stem.lower()
        gen_m = [
            m
            for d in _out_dirs(bd.parent)
            for m in (
                _mtime(d / "synth" / f"{bd.stem}.v"),
                _mtime(d / "synth" / f"{bd.stem}.vhd"),
                _mtime(d / "hdl" / f"{bd.stem}.v"),
                _mtime(d / "hdl" / f"{bd.stem}.vhd"),
            )
            if m is not None
        ]
        if gen_m and bd_m > max(gen_m) + 1:
            msg = f"{bd.name} 比生成物新（输出产品过期，需 generate_target）"
            if (start or "") == "impl":
                err("bd_stale", msg + "；from=impl 不会重生成，请用 from=auto")
            else:
                warn("bd_stale", msg)
            bd_unfresh[bd_stem] = bd_m
        elif not gen_m:
            bd_unfresh[bd_stem] = bd_m
        for d in _out_dirs(bd.parent):
            with contextlib.suppress(OSError):
                for sub in (d / "ip").iterdir():
                    x = sub / f"{sub.name}.xci"
                    if x.is_file():
                        s_low = sub.name.lower()
                        xci_by_stem.setdefault(s_low, x)
                        xci_parent_bd.setdefault(s_low, bd_stem)
    main_runs = {r.synth_run for r in cfg.runs if r.synth_run} | {"synth_1"}
    main_src = {r.src_set for r in cfg.runs if r.run_id in main_runs} | {"sources_1"}
    ooc_stems: set[str] = set()
    for run in cfg.runs:
        if not run.run_type.endswith("Synth") or run.src_set in main_src:
            continue
        name = run.src_set or run.run_id.removesuffix("_synth_1")
        n_low = name.lower()
        ooc_stems.add(n_low)
        src = xci_by_stem.get(n_low) or bd_by_stem.get(n_low)
        for f in cfg.files:
            if f.fileset_name == run.src_set and f.is_ip:
                src = _resolve(f.path_raw, cfg) or src
                break
        parent_bd = xci_parent_bd.get(n_low)
        if parent_bd is None:
            parent_bd = next((b for b in bd_unfresh if n_low.startswith(b + "_")), None)
        bd_m = bd_unfresh.get(parent_bd) if parent_bd else None
        src_m = _mtime(src) if src is not None else None
        if src_m is None and bd_m is None:
            continue
        eff_m = max(m for m in (src_m, bd_m) if m is not None)
        rdir = runs_dir / run.run_id
        dcps = [rdir / f"{name}.dcp"]
        if src is not None:
            dcps.extend(d / f"{name}.dcp" for d in _out_dirs(src.parent))
        dcp_m = max((m for m in (_mtime(d) for d in dcps) if m is not None), default=None)
        if dcp_m is not None and eff_m <= dcp_m + 1:
            continue
        item: dict[str, Any] = {"run": run.run_id}
        if dcp_m is None:
            item["why"] = "no_dcp"
        elif bd_m is not None and (src_m is None or src_m <= dcp_m + 1):
            item["why"] = "bd_newer"
        last = _run_seconds(rdir)
        if last:
            item["last_s"] = last
        stale_runs.append(item)
    for stem, xci_p in xci_by_stem.items():
        if stem in ooc_stems or stem in xci_parent_bd:
            continue
        xm = _mtime(xci_p)
        if xm is None:
            continue
        gm = [
            m
            for d in _out_dirs(xci_p.parent)
            for m in (
                _mtime(d / "synth" / f"{xci_p.stem}.v"),
                _mtime(d / "synth" / f"{xci_p.stem}.vhd"),
                _mtime(d / f"{xci_p.stem}_stub.v"),
                _mtime(d / f"{xci_p.stem}_stub.vhdl"),
            )
            if m is not None
        ]
        if gm and xm > max(gm) + 1:
            msg = f"{xci_p.name} 比生成物新（需重新生成 IP 输出）"
            if (start or "") == "impl":
                err("ip_stale", msg)
            else:
                warn("ip_stale", msg)
    if stale_runs and (start or "") == "impl":
        err(
            "ooc_stale",
            f"{len(stale_runs)} 个 OOC run 过期，from=impl 会触发 12-3563；请用 from=auto",
        )

    for code, msg in _check_locked_ips(bd_files, xci_by_stem, cfg):
        warn(code, msg)

    # ---- 增量 DCP ----
    for attrs in _xpr_runs(xpr_s):
        inc = (attrs.get("IncrementalCheckpoint") or "").strip()
        if not inc:
            continue
        p = _resolve(inc, cfg)
        if p is not None and not p.is_file():
            auto = (attrs.get("AutoIncrementalCheckpoint") or "").lower() == "true"
            tag = "(auto)" if auto else ""
            warn(
                "incr_dcp_missing",
                f"{attrs.get('Id', '?')} 增量 DCP 缺失{tag}: {_short(p, root)}",
            )

    # ---- RTL lint ----
    lint_state = "off"
    if lint:
        lint_files = [
            p for p in hdl_files
            if str(p).lower().endswith(_LINT_EXTS) and not _GEN_IP_RE.search(str(p))
        ]
        lint_state, diags = _run_lint(lint_files)
        for d in diags:
            loc = f"{_short(Path(str(d.get('file', ''))), root)}:{d.get('line', '?')}"
            err("rtl_lint", f"{loc} [{d.get('rule', '')}] {d.get('message', '')}")

    result: dict[str, Any] = {
        "ok": not errors,
        "xpr": _short(xpr_s, str(Path(root).parent)),
        "top": top,
        "files": len(cfg.files),
        "lint": lint_state,
        "errors": errors,
        "warnings": warnings,
    }
    if stale_runs:
        result["ooc_resynth"] = stale_runs
        est = sum(int(r.get("last_s") or 0) for r in stale_runs)
        if est:
            result["ooc_est_serial_s"] = est
    return _finish(result, t0)


def _finish(result: dict[str, Any], t0: float) -> dict[str, Any]:
    result["ms"] = 0
    result = shrink(result)
    result["ms"] = int((time.monotonic() - t0) * 1000)
    return result


def _size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def shrink(result: dict[str, Any], max_bytes: int = MAX_BYTES) -> dict[str, Any]:
    """把预检结果压到 max_bytes 内：先截断消息，再按需丢弃尾部条目并记 ``omitted``。"""
    omitted = 0
    for key in ("ooc_resynth", "warnings", "errors"):
        items = result.get(key)
        if items and len(items) > 24:
            omitted += len(items) - 24
            del items[24:]
    for key in ("errors", "warnings"):
        for item in result.get(key) or []:
            if len(item.get("msg", "")) > 160:
                item["msg"] = item["msg"][:157] + "..."
    for key in ("ooc_resynth", "warnings", "errors"):
        items = result.get(key)
        min_keep = 1 if key == "errors" else 0
        while items and _size(result) > max_bytes - 24 and len(items) > min_keep:
            items.pop()
            omitted += 1
    if omitted:
        result["omitted"] = omitted
    return result


def preflight_target(
    *,
    xpr_build: dict[str, Any] | None = None,
    tcl_file: str | None = None,
    tcl_content: str | None = None,
    cwd: str | None = None,
    tcl_args: Sequence[str] | None = None,
) -> tuple[str, str | None] | None:
    """推断批处理要写的已有 .xpr（xpr_build 或含 open_project 的写工程 Tcl）；否则 None。"""
    if xpr_build and xpr_build.get("xpr"):
        start = str(xpr_build.get("from") or xpr_build.get("start") or "auto").lower()
        return str(xpr_build["xpr"]), start
    from vivado_mcp.concurrency import _strip_tcl_comments, extract_tcl_project_access

    text = tcl_content or ""
    if not text and tcl_file:
        with contextlib.suppress(OSError):
            text = Path(tcl_file).read_text(encoding="utf-8-sig", errors="replace")[:131072]
    body = _strip_tcl_comments(text)
    if not re.search(r"\bopen_project\b", body) or re.search(r"\bcreate_project\b", body):
        return None
    eff_cwd = cwd or (str(Path(tcl_file).resolve().parent) if tcl_file else None)
    access = extract_tcl_project_access(text, tcl_path=tcl_file, cwd=eff_cwd, tcl_args=tcl_args)
    xpr = access.get("xpr_path") or ""
    if access.get("access_mode") != "project_write" or not xpr or not Path(xpr).is_file():
        return None
    return xpr, None


def blocked_payload(result: dict[str, Any], *, cli: bool = False) -> dict[str, Any]:
    flag = "--no-preflight" if cli else "skip_preflight=true"
    compact = shrink(json.loads(json.dumps(result)), max_bytes=MAX_BYTES - 180)
    return {
        "status": "preflight_blocked",
        "preflight": compact,
        "hint": f"未启动 Vivado；修正 errors 后重试，确认可忽略时加 {flag}",
    }


def warnings_brief(result: dict[str, Any]) -> dict[str, Any] | None:
    """启动结果里附带的精简预检信息（仅有 warnings / OOC 重综时）。"""
    brief: dict[str, Any] = {}
    if result.get("warnings"):
        brief["warnings"] = [f"{w['code']}: {w['msg']}"[:140] for w in result["warnings"][:5]]
    if result.get("ooc_resynth"):
        brief["ooc_resynth"] = [r["run"] for r in result["ooc_resynth"][:8]]
        if result.get("ooc_est_serial_s"):
            brief["ooc_est_serial_s"] = result["ooc_est_serial_s"]
    return brief or None


def add_preflight_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("xpr_pos", nargs="?", metavar="XPR", help=".xpr 工程路径（同 --xpr）。")
    parser.add_argument("--xpr", help=".xpr 工程路径。")
    parser.add_argument(
        "--from", dest="flow_from", choices=("auto", "synth", "impl"), default=None,
        help="计划的 xpr_build 起点；impl 时 BD/OOC 过期升级为错误。",
    )
    parser.add_argument("--no-lint", action="store_true", help="跳过 otter-rtl-coding RTL lint。")
    return parser


def preflight_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vivado-mcp preflight",
        description="不启动 Vivado 的工程预检（文件清单/顶层/BD-IP 过期/RTL lint/增量 DCP）。",
    )
    add_preflight_arguments(parser)
    args = parser.parse_args(list(argv) if argv is not None else None)
    xpr = args.xpr or args.xpr_pos
    if not xpr:
        print(json.dumps({"error": "需要 --xpr <工程.xpr>"}, ensure_ascii=False), file=sys.stderr)
        return 2
    result = run_preflight(xpr, start=args.flow_from, lint=not args.no_lint)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("ok") else 1

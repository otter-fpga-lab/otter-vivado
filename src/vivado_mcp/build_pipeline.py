"""Vivado-GUI-grade live flow pipeline aggregator for Console visualization.

Produces a concise, truthful ``pipeline`` structure for every build target
(batch Tcl jobs, OOC synth jobs, remote runs, GUI run monitors, and offline
inspected projects):
  - Macro Vivado Flow stages (Project/BD -> IP OOC -> synth_1 -> impl_1 -> Bitstream)
  - Active sub-steps (5 synth sub-steps / 6 impl sub-steps)
  - Live Design Runs table (main runs + active/failed OOC runs)
  - Honest headline/detail (never claims "all stages complete" for synth-only runs)
  - Top-level Problem Diagnosis object pinpointing failing stage and first ERROR
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from vivado_mcp.batch_jobs import (
    _RE_OOC_IP_RUN,
    _decode_utf8_or_fallback,
    _is_link_or_junction,
    _run_dir_latest_mtime,
    discover_associated_runs_dirs,
)
from vivado_mcp.build_eta import parse_runme_step_timings

_RE_ERR_CODE = re.compile(r"ERROR:\s*\[([^\]]+)\]\s*(.+)")
_RE_FILE_HINT = re.compile(r"\[([^\]\s]+\.(?:sv|v|vh|svh|vhd|xdc|tcl|bd):\d+)\]", re.IGNORECASE)
_RE_PHASE_BRIEF = re.compile(
    r"^\s*(Phase\s+\d+(?:\.\d+)?\b[^|\r\n]*|Start(?:ing)?\s+[^:\r\n]+|Command:\s+\S+)",
    re.IGNORECASE,
)

_SYNTH_SUBSTEP_LABELS: tuple[tuple[str, str], ...] = (
    ("elaborate", "RTL 展开"),
    ("opt_rtl", "RTL 优化"),
    ("tech_map", "工艺映射"),
    ("io_buf", "IO 与缓存"),
    ("netlist", "网表与报告"),
)

_IMPL_SUBSTEP_LABELS: tuple[tuple[str, str], ...] = (
    ("init_design", "初始化"),
    ("opt_design", "逻辑优化"),
    ("place_design", "布局"),
    ("phys_opt_design", "物理优化"),
    ("route_design", "布线"),
    ("write_bitstream", "比特流"),
)


def _fmt_duration(sec: float | None) -> str:
    if sec is None or sec < 0:
        return ""
    s = int(round(sec))
    if s < 60:
        return f"{s}s"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m}m {rem:02d}s"
    h, m2 = divmod(m, 60)
    return f"{h}h {m2:02d}m"


_TCL_INTENT_LOCK = threading.Lock()
_TCL_INTENT_CACHE: dict[tuple[str, int, int, tuple[str, ...], str, str, str], dict[str, Any]] = {}

_RE_TCL_BITSTREAM = re.compile(
    r"\bwrite_bitstream\b|-to_step\s+write_bitstream|\bwrite_device_image\b",
    re.IGNORECASE,
)
_RE_TCL_IMPL = re.compile(
    r"\blaunch_runs\b[^\r\n]*\bimpl_\d+\b|\b(?:place_design|route_design|opt_design)\b",
    re.IGNORECASE,
)
_RE_TCL_SYNTH = re.compile(
    r"\blaunch_runs\b[^\r\n]*\bsynth_\d+\b|\bsynth_design\b",
    re.IGNORECASE,
)
_RE_TCL_OOC_IP = re.compile(r"\bsynth_ip\b|\bgenerate_target\b", re.IGNORECASE)
_RE_TCL_PROJ = re.compile(
    r"\b(?:create_project|open_project|create_bd_design|open_bd_design|make_wrapper|"
    r"update_compile_order|upgrade_ip|create_ip|validate_bd_design)\b",
    re.IGNORECASE,
)
_RE_TCL_LAUNCH_RUNS = re.compile(r"\blaunch_runs\b", re.IGNORECASE)
_RE_TCL_OPEN_DCP = re.compile(r"\bopen_checkpoint\b", re.IGNORECASE)
_RE_TCL_DEBUG_CORE = re.compile(
    r"\b(?:create_debug_core|implement_debug_core|write_debug_probes)\b",
    re.IGNORECASE,
)
_RE_TCL_INCR = re.compile(r"\bread_checkpoint\b[^\r\n]*-incremental\b", re.IGNORECASE)
_RE_TCL_MAX_THREADS = re.compile(
    r"\bset_param\s+general\.maxThreads\s+(\d+)\b",
    re.IGNORECASE,
)
_RE_TCL_XSA = re.compile(r"\bwrite_hw_platform\b", re.IGNORECASE)
_RE_TCL_REPORT = re.compile(
    r"\breport_(?:utilization|timing_summary|clock_interaction|drc|power)\b",
    re.IGNORECASE,
)


def parse_tcl_intent(
    tcl_path: str | Path | None = None,
    *,
    tcl_args: list[str] | None = None,
    kind: str = "",
    target_step: str = "",
    run_name: str = "",
) -> dict[str, Any]:
    """静态解析批处理 Tcl 脚本原计划执行的目标阶段，让用户一眼看懂脚本本来要做到哪一步。"""
    norm_args = tuple(str(a).strip().lower() for a in (tcl_args or []))
    script_name = Path(str(tcl_path)).name if tcl_path else ""
    synth_only_flag = _detect_synth_only_intent(
        tcl_args=tcl_args,
        target_step=target_step,
        run_name=run_name,
        kind=kind,
    )

    if kind in {"ooc_synth", "ooc_dir"}:
        return {
            "target_stage": "ooc_synth",
            "target_label": "OOC 独立模块综合",
            "planned_stages": ["ooc_synth"],
            "has_xsa": False,
            "script_name": script_name or "ooc_synth.tcl",
            "source": "kind",
        }

    if target_step:
        ts_low = target_step.lower()
        if "bitstream" in ts_low or "device_image" in ts_low:
            return {
                "target_stage": "bitstream",
                "target_label": "综合 → 布局布线 → 生成比特流",
                "planned_stages": ["project", "synth", "impl", "bitstream"],
                "has_xsa": False,
                "script_name": script_name,
                "source": "target_step",
            }
        if "route" in ts_low or "impl" in ts_low or "place" in ts_low:
            return {
                "target_stage": "impl",
                "target_label": "综合 → 布局布线",
                "planned_stages": ["project", "synth", "impl"],
                "has_xsa": False,
                "script_name": script_name,
                "source": "target_step",
            }
        if "synth" in ts_low:
            return {
                "target_stage": "synth",
                "target_label": "仅顶层综合 (synth_1)",
                "planned_stages": ["project", "synth"],
                "has_xsa": False,
                "script_name": script_name,
                "source": "target_step",
            }

    p: Path | None = None
    st_mns = 0
    st_sz = 0
    if tcl_path:
        cand = Path(str(tcl_path))
        if cand.is_file() and not _is_link_or_junction(cand):
            with contextlib.suppress(OSError):
                st = cand.stat()
                p = cand
                st_mns = int(st.st_mtime_ns)
                st_sz = int(st.st_size)

    cache_key = (
        os.path.normcase(str(p)) if p is not None else "",
        st_mns,
        st_sz,
        norm_args,
        kind,
        target_step,
        run_name,
    )
    with _TCL_INTENT_LOCK:
        hit = _TCL_INTENT_CACHE.get(cache_key)
        if hit is not None:
            return dict(hit)

    has_bit = False
    has_impl = False
    has_synth = False
    has_proj = False
    has_xsa = False
    has_report = False
    has_open_dcp = False
    has_launch_runs = False
    has_debug_core = False
    has_incr = False
    script_max_threads: int | None = None
    source = "inferred"

    if p is not None:
        source = "tcl_static"
        try:
            with p.open("rb") as fh:
                raw = fh.read(32768)
            text = _decode_utf8_or_fallback(raw)
            code_lines = [
                ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")
            ]
            code = "\n".join(code_lines)
            has_bit = bool(_RE_TCL_BITSTREAM.search(code))
            has_impl = bool(_RE_TCL_IMPL.search(code))
            has_synth = bool(_RE_TCL_SYNTH.search(code))
            has_proj = bool(_RE_TCL_PROJ.search(code) or _RE_TCL_OOC_IP.search(code))
            has_xsa = bool(_RE_TCL_XSA.search(code))
            has_report = bool(_RE_TCL_REPORT.search(code))
            has_open_dcp = bool(_RE_TCL_OPEN_DCP.search(code))
            has_launch_runs = bool(_RE_TCL_LAUNCH_RUNS.search(code))
            has_debug_core = bool(_RE_TCL_DEBUG_CORE.search(code))
            has_incr = bool(_RE_TCL_INCR.search(code))
            mt_matches = _RE_TCL_MAX_THREADS.findall(code)
            if mt_matches:
                with contextlib.suppress(ValueError):
                    script_max_threads = max(int(v) for v in mt_matches)
        except OSError:
            source = "inferred"

    if synth_only_flag:
        has_bit = False
        has_impl = False
        has_synth = True

    xsa_suffix = " + 导出 XSA" if has_xsa else ""
    is_checkpoint_flow = has_open_dcp and not has_proj and not has_launch_runs and not has_synth
    if is_checkpoint_flow:
        if has_bit:
            if has_debug_core:
                lbl = f"检查点插 ILA → 布局布线 → 生成比特流{xsa_suffix}"
            elif has_incr:
                lbl = f"检查点增量实现 → 生成比特流{xsa_suffix}"
            else:
                lbl = f"检查点实现 → 布局布线 → 生成比特流{xsa_suffix}"
            res = {
                "target_stage": "bitstream",
                "target_label": lbl,
                "planned_stages": ["project", "impl", "bitstream"],
                "flow_mode": "checkpoint_impl",
                "has_xsa": has_xsa,
                "has_debug_core": has_debug_core,
                "has_incremental": has_incr,
                "script_max_threads": script_max_threads,
                "script_name": script_name,
                "source": source,
            }
        elif has_impl:
            lbl = (
                f"检查点增量实现 → 布局布线{xsa_suffix}"
                if has_incr
                else f"检查点实现 → 布局布线{xsa_suffix}"
            )
            res = {
                "target_stage": "impl",
                "target_label": lbl,
                "planned_stages": ["project", "impl"],
                "flow_mode": "checkpoint_impl",
                "has_xsa": has_xsa,
                "has_debug_core": has_debug_core,
                "has_incremental": has_incr,
                "script_max_threads": script_max_threads,
                "script_name": script_name,
                "source": source,
            }
        else:
            res = {
                "target_stage": "project",
                "target_label": "检查点只读分析 / 导出报告",
                "planned_stages": ["project"],
                "flow_mode": "checkpoint_read",
                "has_xsa": has_xsa,
                "has_debug_core": has_debug_core,
                "has_incremental": has_incr,
                "script_max_threads": script_max_threads,
                "script_name": script_name,
                "source": source,
            }
    elif has_bit:
        res = {
            "target_stage": "bitstream",
            "target_label": f"综合 → 布局布线 → 生成比特流{xsa_suffix}",
            "planned_stages": ["project", "ip_ooc", "synth", "impl", "bitstream"],
            "flow_mode": "project",
            "has_xsa": has_xsa,
            "script_max_threads": script_max_threads,
            "script_name": script_name,
            "source": source,
        }
    elif has_impl:
        res = {
            "target_stage": "impl",
            "target_label": f"综合 → 布局布线{xsa_suffix}",
            "planned_stages": ["project", "ip_ooc", "synth", "impl"],
            "flow_mode": "project",
            "has_xsa": has_xsa,
            "script_max_threads": script_max_threads,
            "script_name": script_name,
            "source": source,
        }
    elif has_synth:
        res = {
            "target_stage": "synth",
            "target_label": f"仅顶层综合 (synth_1){xsa_suffix}",
            "planned_stages": ["project", "ip_ooc", "synth"],
            "flow_mode": "project",
            "has_xsa": has_xsa,
            "script_max_threads": script_max_threads,
            "script_name": script_name,
            "source": source,
        }
    elif has_xsa:
        res = {
            "target_stage": "project",
            "target_label": "导出硬件平台 (.xsa)",
            "planned_stages": ["project"],
            "flow_mode": "project",
            "has_xsa": True,
            "script_max_threads": script_max_threads,
            "script_name": script_name,
            "source": source,
        }
    elif has_proj:
        res = {
            "target_stage": "project",
            "target_label": "工程 / BD / IP 维护脚本",
            "planned_stages": ["project"],
            "flow_mode": "project",
            "has_xsa": False,
            "script_max_threads": script_max_threads,
            "script_name": script_name,
            "source": source,
        }
    elif has_report:
        res = {
            "target_stage": "project",
            "target_label": "报告导出与检查脚本",
            "planned_stages": ["project"],
            "flow_mode": "project",
            "has_xsa": False,
            "script_max_threads": script_max_threads,
            "script_name": script_name,
            "source": source,
        }
    else:
        res = {
            "target_stage": "unknown",
            "target_label": f"Tcl 脚本 ({script_name})" if script_name else "Vivado 工程构建",
            "planned_stages": [],
            "flow_mode": "project",
            "has_xsa": False,
            "script_max_threads": script_max_threads,
            "script_name": script_name,
            "source": source,
        }

    with _TCL_INTENT_LOCK:
        if len(_TCL_INTENT_CACHE) >= 128:
            _TCL_INTENT_CACHE.clear()
        _TCL_INTENT_CACHE[cache_key] = dict(res)
    return res


def _detect_synth_only_intent(
    *,
    tcl_args: list[str] | None = None,
    target_step: str = "",
    run_name: str = "",
    kind: str = "",
) -> bool:
    if kind in {"ooc_synth", "ooc_dir"}:
        return True
    if target_step.lower() == "synth_design":
        return True
    if run_name.lower().startswith("synth"):
        return True
    args = [str(a).strip().lower() for a in (tcl_args or [])]
    for idx, tok in enumerate(args):
        if tok in {"-synth_only", "--synth-only", "-synth-only", "synth_only"}:
            if idx + 1 < len(args) and args[idx + 1] in {"0", "false", "no", "off"}:
                return False
            return True
        if tok in {"-synth_only=1", "--synth-only=1", "-synth_only=true", "--synth-only=true"}:
            return True
    return False


def _read_tail_lines(path: Path, max_bytes: int = 32768) -> list[str]:
    if not path.is_file() or _is_link_or_junction(path):
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read(max_bytes)
        text = _decode_utf8_or_fallback(
            raw, offset_nonzero=(size > max_bytes), final=(size <= max_bytes)
        )
        lines = text.splitlines()
        if size > max_bytes and lines:
            lines = lines[1:]
        return lines
    except OSError:
        return []


def _extract_first_error_from_log(log_path: Path) -> dict[str, str] | None:
    lines = _read_tail_lines(log_path, max_bytes=65536)
    for raw in lines:
        s = raw.strip()
        if not s.startswith("ERROR:"):
            continue
        m_code = _RE_ERR_CODE.match(s)
        code = m_code.group(1).strip() if m_code else ""
        msg = m_code.group(2).strip() if m_code else s.removeprefix("ERROR:").strip()
        m_file = _RE_FILE_HINT.search(s)
        fhint = m_file.group(1) if m_file else ""
        return {
            "code": code,
            "message": msg[:260],
            "file_hint": fhint,
            "log_path": str(log_path),
        }
    return None


def _extract_live_log_tail(log_path: Path | str | None, max_lines: int = 5) -> list[dict[str, Any]]:
    """Read the latest meaningful lines from an active Vivado runme.log / vivado.log."""
    if not log_path:
        return []
    p = Path(str(log_path))
    raw_lines = _read_tail_lines(p, max_bytes=16384)
    if not raw_lines:
        return []
    meaningful: list[str] = []
    for raw in raw_lines:
        s = raw.strip()
        if not s:
            continue
        # Skip pure ASCII border / separator lines
        if len(s) >= 3 and all(ch in "-=*+_~|" for ch in s):
            continue
        meaningful.append(s[:180])
    picked = meaningful[-max_lines:]
    return [{"line": idx, "text": txt} for idx, txt in enumerate(picked, 1)]


def _count_log_diags_fast(log_path: Path) -> tuple[int, int, str]:
    """Quickly estimate (errors, critical_warnings, last_phase) from runme.log tail."""
    lines = _read_tail_lines(log_path, max_bytes=32768)
    errs = 0
    cws = 0
    phase = ""
    for raw in lines:
        s = raw.strip()
        if s.startswith("ERROR:"):
            errs += 1
        elif s.startswith("CRITICAL WARNING:"):
            cws += 1
        else:
            m = _RE_PHASE_BRIEF.match(s)
            if m:
                phase = m.group(1).strip()[:72]
    return errs, cws, phase


def _inspect_run_subdir_fast(
    sub: Path,
    *,
    is_ooc: bool = False,
    min_mtime: float = 0.0,
    max_mtime: float = 0.0,
    job_running: bool = False,
) -> dict[str, Any]:
    """Fast, read-only inspection of one ``.runs/<run_name>`` directory."""
    name = sub.name
    begin_f = sub / ".vivado.begin.rst"
    end_f = sub / ".vivado.end.rst"
    err_f = sub / ".vivado.error.rst"
    log_f = sub / "runme.log"

    def _safe_mtime(p: Path) -> float | None:
        if _is_link_or_junction(p) or not p.is_file():
            return None
        try:
            return float(p.stat().st_mtime)
        except OSError:
            return None

    b_mt = _safe_mtime(begin_f)
    e_mt = _safe_mtime(end_f)
    err_mt = _safe_mtime(err_f)
    l_mt = _safe_mtime(log_f)
    latest_mt = max((m for m in (b_mt, e_mt, err_mt, l_mt) if m is not None), default=0.0)
    if latest_mt <= 0.0:
        latest_mt = _run_dir_latest_mtime(sub)

    # Freshness check for main runs (synth_1 / impl_1) when tied to a specific job window.
    # OOC IP runs are often reused from cache across builds, so completed OOC runs stay "done".
    stale_for_job = False
    if not is_ooc and min_mtime > 0.0 and latest_mt > 0.0:
        if latest_mt < min_mtime:
            stale_for_job = True
        elif max_mtime > 0.0 and latest_mt > max_mtime:
            stale_for_job = True

    state = "not_run"
    elapsed_sec: float | None = None
    if stale_for_job:
        state = "not_run"
    elif err_mt is not None and (e_mt is None or err_mt >= e_mt):
        state = "failed"
        if b_mt is not None and err_mt >= b_mt:
            elapsed_sec = round(err_mt - b_mt, 1)
    elif b_mt is not None and (e_mt is None or e_mt < b_mt - 0.5):
        # Begin marker newer than end marker -> running (if job running or recently updated)
        if job_running or (time.time() - max(b_mt, l_mt or 0.0) < 900.0):
            state = "active"
            elapsed_sec = round(max(0.0, time.time() - b_mt), 1)
        else:
            state = "failed"
    elif e_mt is not None:
        state = "done"
        if b_mt is not None and e_mt >= b_mt:
            elapsed_sec = round(e_mt - b_mt, 1)
    elif l_mt is not None:
        state = "active" if job_running else "done"

    info: dict[str, Any] = {
        "name": name,
        "kind": "ooc" if is_ooc else ("impl" if name.lower().startswith("impl") else "synth"),
        "state": state,
        "elapsed_sec": elapsed_sec,
        "started_at": round(b_mt, 3) if (state == "active" and b_mt is not None) else None,
        "phase": "",
        "errors": 0,
        "cw": 0,
        "log_path": str(log_f) if l_mt is not None else "",
        "dir_path": str(sub),
        "latest_mtime": latest_mt,
        "stale_for_job": stale_for_job,
        "fresh_in_job": (
            latest_mt > 0.0
            and (min_mtime <= 0.0 or latest_mt >= min_mtime)
            and (max_mtime <= 0.0 or latest_mt <= max_mtime)
        ),
        "parsed": None,
        "artifacts": [],
    }

    # For OOC runs, only touch runme.log if active or failed (keeps 25-IP scan <5 ms!)
    if is_ooc:
        if state in {"active", "failed"} and l_mt is not None:
            errs, cws, phase = _count_log_diags_fast(log_f)
            info["errors"] = errs
            info["cw"] = cws
            info["phase"] = phase or ("综合失败" if state == "failed" else "综合中")
        elif state == "done":
            info["phase"] = "已完成"
        return info

    # Main run (synth_1 / impl_1): parse step timings and check bitstream artifacts
    if state != "not_run" and l_mt is not None:
        parsed = parse_runme_step_timings(log_f, run_name=name)
        info["parsed"] = parsed
        if parsed.get("total_sec") is not None:
            if elapsed_sec is not None:
                # Keep real wall-clock run span (.vivado.end.rst - .vivado.begin.rst) which
                # includes link_design, DCP writes and reports; never shrink to sub-step sum.
                info["elapsed_sec"] = round(
                    max(float(elapsed_sec), float(parsed["total_sec"])), 1
                )
            else:
                info["elapsed_sec"] = parsed["total_sec"]
        elif elapsed_sec is None and parsed.get("latest_log_elapsed_sec") is not None:
            info["elapsed_sec"] = parsed["latest_log_elapsed_sec"]
        if parsed.get("has_error") and state != "active":
            info["state"] = "failed"
        elif parsed.get("is_completed") and not parsed.get("has_error") and state != "active":
            info["state"] = "done"
        elif (
            e_mt is None
            and not parsed.get("is_completed")
            and bool(parsed.get("active_step_id"))
            and state != "active"
        ):
            info["state"] = "active" if job_running else "failed"

        errs, cws, phase = _count_log_diags_fast(log_f)
        info["errors"] = errs
        info["cw"] = cws
        if parsed.get("active_subphase") and info["state"] == "active":
            info["phase"] = str(parsed["active_subphase"])
        elif phase:
            info["phase"] = phase
        elif info["state"] == "done":
            info["phase"] = "已完成"

    if info["kind"] == "impl" and state != "not_run":
        artifacts: list[str] = []
        with contextlib.suppress(OSError):
            for entry in sorted(sub.iterdir()):
                if entry.is_file() and not _is_link_or_junction(entry):
                    if entry.suffix.lower() in {".bit", ".ltx", ".bin", ".pdi"}:
                        if min_mtime <= 0.0 or entry.stat().st_mtime >= min_mtime:
                            artifacts.append(entry.name)
        info["artifacts"] = artifacts[:6]

    return info


def _build_substeps_from_eta_or_parsed(
    *,
    flow: str,
    parsed: dict[str, Any] | None,
    eta: dict[str, Any] | None,
    stage_state: str,
    run_elapsed_sec: float | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Build crisp substep list for the active or focused synth/impl run."""
    now_ts = time.time()
    if isinstance(eta, dict) and isinstance(eta.get("steps"), list) and eta["steps"]:
        out: list[dict[str, Any]] = []
        for s in eta["steps"]:
            if not isinstance(s, dict):
                continue
            st = str(s.get("state") or s.get("status") or "pending")
            if st == "running":
                st = "active"
            sec_val = (
                s.get("elapsed_sec")
                if s.get("elapsed_sec") is not None
                else s.get("actual_sec")
            )
            st_at = s.get("started_at")
            if st == "active" and st_at is None and isinstance(sec_val, (int, float)):
                st_at = round(now_ts - max(0.0, float(sec_val)), 3)
            out.append(
                {
                    "id": str(s.get("id") or ""),
                    "label": str(s.get("label") or s.get("id") or ""),
                    "state": st,
                    "sec": sec_val,
                    "started_at": st_at if st == "active" else None,
                }
            )
        return out, str(eta.get("active_subphase") or "")

    if not isinstance(parsed, dict) or not parsed.get("flow"):
        return [], ""

    pflow = parsed["flow"]
    done_ids = set(parsed.get("completed_step_ids") or [])
    done_sec = parsed.get("completed_steps_sec") or {}
    active_id = str(parsed.get("active_step_id") or "")
    specs = _SYNTH_SUBSTEP_LABELS if (pflow == "synth" or flow == "synth") else _IMPL_SUBSTEP_LABELS
    done_sum = sum(
        float(v) for k, v in done_sec.items() if k in done_ids and isinstance(v, (int, float))
    )
    out = []
    for sid, label in specs:
        if sid in done_ids:
            st = "done"
            sec_v = done_sec.get(sid)
            st_at = None
        elif sid == active_id:
            st = "failed" if stage_state == "failed" else "active"
            if isinstance(run_elapsed_sec, (int, float)) and run_elapsed_sec >= 0:
                sec_v = round(max(0.0, float(run_elapsed_sec) - done_sum), 1)
                st_at = round(now_ts - sec_v, 3) if st == "active" else None
            else:
                sec_v = None
                st_at = None
        else:
            st = "pending"
            sec_v = None
            st_at = None
        out.append(
            {
                "id": sid,
                "label": label,
                "state": st,
                "sec": sec_v,
                "started_at": st_at,
            }
        )
    return out, str(parsed.get("active_subphase") or "")


def _decode_crash_exit_code(exit_code: Any) -> tuple[str, str, str]:
    """Decode Windows NTSTATUS / POSIX crash exit codes into (hex_str, category, label)."""
    if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code == 0:
        return "", "", ""
    u32 = exit_code & 0xFFFFFFFF
    if exit_code in (3221226356, -1073740940, 0xC0000374) or u32 == 0xC0000374:
        return (
            "0xC0000374",
            "windows_heap_oom",
            "Windows 堆损坏 / 虚拟内存提交不足崩溃 (0xC0000374)",
        )
    if exit_code in (3221225477, -1073741819, 0xC0000005) or u32 == 0xC0000005:
        return (
            "0xC0000005",
            "access_violation",
            "非法内存访问崩溃 / Access Violation (0xC0000005)",
        )
    if exit_code in (3221225725, -1073741571, 0xC00000FD) or u32 == 0xC00000FD:
        return (
            "0xC00000FD",
            "stack_overflow",
            "堆栈溢出崩溃 (0xC00000FD)",
        )
    if exit_code in (3221225786, -1073741510, 0xC000013A) or u32 == 0xC000013A:
        return (
            "0xC000013A",
            "interrupted",
            "外部中断终止 / Ctrl+C (0xC000013A)",
        )
    if exit_code < 0 or u32 >= 0xC0000000:
        return (
            f"0x{u32:08X}" if u32 >= 0x80000000 else str(exit_code),
            "crash",
            f"进程异常终止 (exit={exit_code})",
        )
    return "", "", ""


def _estimate_log_impl_progress_pct(
    parsed: dict[str, Any],
    *,
    has_bitstream_target: bool,
) -> int:
    """Compute smooth weighted progress % for log-driven impl (checkpoint / non-project)."""
    done = set(parsed.get("completed_step_ids") or [])
    active = str(parsed.get("active_step_id") or "")
    rphase = parsed.get("route_phase_num")
    if "write_bitstream" in done:
        return 100
    if active == "write_bitstream":
        return 95
    if "route_design" in done:
        return 92 if has_bitstream_target else 98
    if active == "route_design":
        base = 62
        span = 28 if has_bitstream_target else 34
        if isinstance(rphase, (int, float)) and rphase > 0:
            frac = min(0.95, max(0.05, float(rphase) / 10.0))
            return min(92, base + int(round(span * frac)))
        return 66
    if "phys_opt_design" in done:
        return 60
    if active == "phys_opt_design":
        return 55
    if "place_design" in done:
        return 52
    if active == "place_design":
        return 36
    if "opt_design" in done:
        return 25
    if active == "opt_design":
        return 16
    return 8


def _build_problem(
    *,
    status: str,
    stage_id: str,
    stage_label: str,
    item: dict[str, Any],
    failed_log_path: str = "",
    failed_step: str = "",
    failed_subphase: str = "",
    peak_mem_mb: float | None = None,
    intent: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    diags = item.get("diagnostics") or {}
    errors = int(diags.get("errors") or 0)
    cws = int(diags.get("critical_warnings") or 0)
    is_failed = status in {"failed", "cancelled", "timeout", "stalled", "memory_critical"}
    if not is_failed and errors <= 0:
        return None

    code = ""
    message = ""
    file_hint = ""
    log_path = failed_log_path or str(item.get("log_path") or "")

    # 1. Check failed sub-run log first for the most specific Vivado ERROR
    if failed_log_path:
        lp = Path(failed_log_path)
        hit = _extract_first_error_from_log(lp)
        if hit:
            code = hit["code"]
            message = hit["message"]
            file_hint = hit["file_hint"]

    # 2. Check structured issues on item
    if not message:
        issues = diags.get("all_issues") or diags.get("top_issues") or []
        for iss in issues:
            if isinstance(iss, dict) and str(iss.get("severity") or "").lower() == "error":
                code = str(iss.get("id") or iss.get("code") or "")
                message = str(iss.get("message") or "")[:260]
                m_f = _RE_FILE_HINT.search(message)
                if m_f:
                    file_hint = m_f.group(1)
                break

    forensics = item.get("forensics") if isinstance(item.get("forensics"), dict) else {}
    exit_code = item.get("exit_code")
    exit_hex, crash_cat, crash_lbl = _decode_crash_exit_code(exit_code)
    is_crash = bool(crash_cat or forensics.get("silent_exit_suspected"))

    # 3. Fallback to forensics / error_message / primary vivado.log
    if not message:
        if forensics.get("reason"):
            message = str(forensics["reason"])[:260]
    if not message and item.get("error_message"):
        message = str(item["error_message"])[:260]
    if not message and item.get("log_path"):
        hit2 = _extract_first_error_from_log(Path(str(item["log_path"])))
        if hit2:
            code = hit2["code"]
            message = hit2["message"]
            file_hint = hit2["file_hint"]
            log_path = hit2["log_path"]
    if not message and crash_lbl:
        message = crash_lbl
    if not message:
        message = "构建异常中止，请查看对应阶段日志定位具体错误。"

    # Collect environment clues & actionable retrospective suggestions
    env_clues: list[str] = []
    suggestions: list[str] = []
    init_max_threads = ""
    for fitem in forensics.get("vivado_init") or []:
        if isinstance(fitem, dict) and fitem.get("exists") and fitem.get("max_threads"):
            init_max_threads = str(fitem["max_threads"])
            env_clues.append(
                f"Vivado_init.tcl 设了 general.maxThreads={init_max_threads}"
            )
            break
    script_mt = (intent or {}).get("script_max_threads")
    if isinstance(script_mt, int) and script_mt > 0:
        env_clues.append(f"Tcl 脚本设了 general.maxThreads={script_mt}")
    if isinstance(peak_mem_mb, (int, float)) and peak_mem_mb > 0:
        env_clues.append(f"峰值进程内存 {peak_mem_mb / 1024.0:.2f} GB ({int(peak_mem_mb)} MB)")
    for ev in (forensics.get("crash_events") or [])[:2]:
        if isinstance(ev, dict):
            fm = ev.get("faulting_module") or ""
            ec = ev.get("exception_code") or ""
            if fm or ec:
                env_clues.append(f"Windows WER: {ec} {fm}".strip())

    step_disp = failed_step or ""
    sub_disp = failed_subphase or ""
    if not sub_disp and item.get("current_phase"):
        cp = str(item["current_phase"]).strip()
        if cp and not cp.startswith("[child]"):
            sub_disp = cp[:72]

    is_detached = (
        is_failed
        and not code
        and not is_crash
        and errors == 0
        and ("脱离托管" in message or "监控中断" in message)
    )
    if is_detached:
        suggestions.append(
            "该记录源于原宿主/MCP 重启后失去对历史进程的托管监控，通常不是 RTL 或时序设计报错；"
            "请核对对应阶段日志或进程页，确认原 Vivado 已退出后再重新发起构建。"
        )
    elif crash_cat == "windows_heap_oom":
        if (
            step_disp == "route_design"
            or "route" in sub_disp.lower()
            or "topology" in sub_disp.lower()
        ):
            suggestions.append(
                "在 route_design 前挂单线程钩子（set_param general.maxThreads 1），"
                "布线完成后恢复，可有效规避 Vivado 2024.2 Windows 多线程路由 0xC0000374 堆崩溃。"
            )
        if init_max_threads and int(init_max_threads) >= 6:
            suggestions.append(
                f"检查全局 Vivado_init.tcl（当前 maxThreads={init_max_threads}），"
                "大型器件或增量实现建议降至 4 以下并在布线前强制降为 1。"
            )
        suggestions.append(
            "检查 Windows 虚拟内存提交余量与后台高内存进程；"
            "避免同机多路重型布局布线同时争抢提交上限。"
        )
    elif crash_cat == "access_violation":
        suggestions.append(
            "Vivado 内部触发 0xC0000005 内存访问异常，常见于增量检查点/ILA 网表重布线或多线程并发；"
            "建议关闭多线程（maxThreads=1）或清理增量参考检查点后重试。"
        )
    elif code.lower().startswith("chipscope") or code.lower().startswith("ip_flow 19-3458"):
        suggestions.append(
            "ILA / Debug Core 插入失败：核对 dbg_hub 时钟、探针位宽/深度参数"
            "（如 ALL_PROBE_SAME_MU_CNT / C_PROBE*_WIDTH）及网表未被优化裁剪。"
        )
    elif code.lower().startswith("common 17-162") or "invalid option value" in message.lower():
        suggestions.append(
            "Tcl 命令参数为空或网表未命中：在 connect_debug_port / get_nets 前"
            "检查集合非空并改用 -hierarchical 精确匹配。"
        )
    elif is_crash:
        suggestions.append(
            "子进程未见 'Exiting Vivado' 即退出：请核对最后阶段日志、内存峰值及线程数配置。"
        )

    loc_part = stage_label
    if step_disp:
        loc_part = f"{stage_label} · {step_disp}"

    if is_failed:
        if is_detached:
            summary = f"原构建会话在「{loc_part}」中断（宿主重启脱离托管）"
            short_tag = f"托管中断 · {step_disp or stage_label}"
        elif crash_cat == "windows_heap_oom":
            summary = f"在「{loc_part}」发生 0xC0000374 堆/内存崩溃"
            short_tag = f"崩溃 0xC0000374 · {step_disp or stage_label}"
        elif exit_hex:
            summary = f"在「{loc_part}」异常崩溃 ({exit_hex})"
            short_tag = f"崩溃 {exit_hex} · {step_disp or stage_label}"
        else:
            summary = (
                f"在「{loc_part}」阶段失败"
                + (f"（共 {errors} 处错误）" if errors > 0 else "")
            )
            short_tag = (
                f"报错 [{code}] · {step_disp or stage_label}"
                if code
                else (
                    f"{step_disp or stage_label} 失败 ({errors} 错误)"
                    if errors > 0
                    else f"{step_disp or stage_label} 失败"
                )
            )
    else:
        summary = f"检测到 {errors} 处错误（{loc_part}）"
        short_tag = f"{errors} 处错误 · {step_disp or stage_label}"

    return {
        "stage_id": stage_id,
        "stage_label": stage_label,
        "failed_step": step_disp,
        "failed_subphase": sub_disp,
        "summary": summary,
        "short_tag": short_tag,
        "category": (
            "detached" if is_detached else (crash_cat or ("tcl_error" if code else "error"))
        ),
        "is_crash": is_crash,
        "exit_code": exit_code,
        "exit_code_hex": exit_hex,
        "peak_mem_mb": peak_mem_mb,
        "code": code,
        "message": message,
        "file_hint": file_hint,
        "env_clues": env_clues,
        "suggestions": suggestions,
        "errors": errors,
        "critical_warnings": cws,
        "log_path": log_path,
    }


def _find_runs_dir_for_item(item: dict[str, Any]) -> Path | None:
    for key in ("runs_dir",):
        raw = item.get(key)
        if raw:
            p = Path(str(raw))
            if p.is_dir() and not _is_link_or_junction(p):
                return p
    xpr = item.get("xpr_path") or item.get("project_file")
    if xpr:
        xp = Path(str(xpr))
        cand = xp.parent / f"{xp.stem}.runs"
        if cand.is_dir() and not _is_link_or_junction(cand):
            return cand
    rdir = item.get("run_dir") or item.get("directory")
    if rdir:
        rp = Path(str(rdir))
        if rp.name.lower().endswith(".runs") and rp.is_dir():
            return rp
        if rp.parent.name.lower().endswith(".runs") and rp.parent.is_dir():
            return rp.parent
    odir = item.get("output_dir") or item.get("target_path")
    if odir:
        op = Path(str(odir))
        if op.name.lower().endswith(".runs") and op.is_dir():
            return op
        if op.parent.name.lower().endswith(".runs") and op.parent.is_dir():
            return op.parent
    cands = discover_associated_runs_dirs(
        item.get("tcl_path"),
        cwd=item.get("cwd"),
        output_dir=item.get("output_dir"),
        log_path=item.get("log_path"),
        tcl_args=item.get("tcl_args") if isinstance(item.get("tcl_args"), list) else None,
    )
    return cands[0] if cands else None


def compute_build_pipeline(
    item: dict[str, Any],
    *,
    source: str = "batch_job",
) -> dict[str, Any] | None:
    """Compute a Vivado-GUI-style live flow pipeline object for any console build target."""
    if not isinstance(item, dict):
        return None

    raw_status = str(item.get("status") or item.get("state") or "").strip().lower()
    if raw_status in {"running", "queued"}:
        norm_status = "running"
    elif raw_status in {"completed", "succeeded", "stage_complete", "reached"}:
        norm_status = "completed"
    elif raw_status in {"cancelled", "canceled"}:
        norm_status = "cancelled"
    elif raw_status in {
        "failed",
        "error",
        "silent_exit",
        "early_error",
        "timeout",
        "stalled",
        "memory_critical",
    }:
        norm_status = "failed"
    else:
        norm_status = "completed" if source == "inspected" else (raw_status or "unknown")

    kind = str(item.get("kind") or "")
    eta = item.get("eta") if isinstance(item.get("eta"), dict) else None
    tcl_args = item.get("tcl_args") if isinstance(item.get("tcl_args"), list) else None
    target_step = str(item.get("target_step") or "")
    run_name = str(item.get("run_name") or "")
    synth_only = _detect_synth_only_intent(
        tcl_args=tcl_args,
        target_step=target_step,
        run_name=run_name,
        kind=kind,
    )
    intent = parse_tcl_intent(
        item.get("tcl_path"),
        tcl_args=tcl_args,
        kind=kind,
        target_step=target_step,
        run_name=run_name,
    )
    if intent.get("target_stage") == "synth":
        synth_only = True
    planned_set = set(intent.get("planned_stages") or [])

    runs_dir = _find_runs_dir_for_item(item)

    # Case 1: Standalone OOC module synthesis (no project .runs)
    if kind in {"ooc_synth", "ooc_dir"} and runs_dir is None:
        substeps, subphase = _build_substeps_from_eta_or_parsed(
            flow="synth",
            parsed=None,
            eta=eta,
            stage_state="active" if norm_status == "running" else norm_status,
        )
        active_sub = next((s for s in substeps if s["state"] == "active"), None)
        done_cnt = sum(1 for s in substeps if s["state"] == "done")
        total_cnt = len(substeps) or 5
        top_name = str(item.get("top") or item.get("project") or "OOC 模块")
        if norm_status == "running":
            step_lbl = active_sub["label"] if active_sub else "准备中"
            headline = f"正在 OOC 综合：{step_lbl}" + (
                f" ({done_cnt + 1}/{total_cnt})" if substeps else ""
            )
            detail = subphase or str(item.get("current_phase") or "Vivado 正在执行独立模块综合")
        elif norm_status == "completed":
            headline = f"已完成：OOC 综合 ({top_name})"
            el = _fmt_duration(item.get("elapsed_sec"))
            detail = f"独立模块综合完成{f' · 耗时 {el}' if el else ''}（无布局布线与比特流阶段）"
        else:
            headline = f"OOC 综合失败 ({top_name})"
            detail = str(item.get("error_message") or "请查看诊断与日志")

        stage_st = (
            "active"
            if norm_status == "running"
            else ("done" if norm_status == "completed" else "failed")
        )
        if stage_st == "active" and active_sub:
            ooc_stage_detail = active_sub["label"]
        elif stage_st == "done":
            ooc_stage_detail = "已完成"
        elif stage_st == "failed":
            ooc_stage_detail = "失败"
        else:
            ooc_stage_detail = "待执行"
        stages = [
            {
                "id": "synth",
                "label": "OOC 综合",
                "state": stage_st,
                "detail": ooc_stage_detail,
                "elapsed_sec": item.get("elapsed_sec"),
                "errors": int((item.get("diagnostics") or {}).get("errors") or 0),
                "cw": int((item.get("diagnostics") or {}).get("critical_warnings") or 0),
                "log_path": str(item.get("log_path") or ""),
            }
        ]
        problem = _build_problem(
            status=norm_status,
            stage_id="synth",
            stage_label=f"OOC 综合 ({top_name})",
            item=item,
        )
        ooc_live_tail = (
            _extract_live_log_tail(item.get("log_path"), max_lines=5)
            if norm_status == "running"
            else []
        )
        ooc_live_src = (
            Path(str(item.get("log_path"))).name
            if (ooc_live_tail and item.get("log_path"))
            else ""
        )
        return {
            "scope": "ooc",
            "status": norm_status,
            "headline": headline,
            "detail": detail,
            "active_stage_id": "synth" if norm_status in {"running", "failed"} else "",
            "progress_pct": (
                eta.get("estimated_pct")
                if eta and eta.get("estimated_pct") is not None
                else (100 if norm_status == "completed" else None)
            ),
            "synth_only_intent": True,
            "stages": stages,
            "active_substeps": substeps,
            "active_subphase": subphase,
            "live_log_tail": ooc_live_tail,
            "live_log_source": ooc_live_src,
            "ooc_summary": None,
            "sub_runs": [],
            "problem": problem,
            "intent": intent,
        }

    # Case 2: Project build with discovered <PRJ>.runs/ directory
    if runs_dir is not None and runs_dir.is_dir():
        started_at = float(item.get("started_at") or 0.0)
        raw_fin = item.get("finished_at")
        finished_at = float(raw_fin) if isinstance(raw_fin, (int, float)) else None
        # Only enforce job time window for concrete batch jobs (not offline project inspect)
        min_mt = (started_at - 15.0) if (source == "batch_job" and started_at > 0) else 0.0
        max_mt = (
            (finished_at + 120.0)
            if (source == "batch_job" and norm_status != "running" and finished_at)
            else 0.0
        )

        synth_info: dict[str, Any] | None = None
        impl_info: dict[str, Any] | None = None
        ooc_infos: list[dict[str, Any]] = []

        with contextlib.suppress(OSError):
            for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name.lower()):
                if not entry.is_dir() or _is_link_or_junction(entry):
                    continue
                low = entry.name.lower()
                if low == "synth_1":
                    synth_info = _inspect_run_subdir_fast(
                        entry,
                        is_ooc=False,
                        min_mtime=min_mt,
                        max_mtime=max_mt,
                        job_running=(norm_status == "running"),
                    )
                elif low == "impl_1":
                    impl_info = _inspect_run_subdir_fast(
                        entry,
                        is_ooc=False,
                        min_mtime=min_mt,
                        max_mtime=max_mt,
                        job_running=(norm_status == "running"),
                    )
                elif _RE_OOC_IP_RUN.match(low):
                    ooc_infos.append(
                        _inspect_run_subdir_fast(
                            entry,
                            is_ooc=True,
                            min_mtime=min_mt,
                            max_mtime=max_mt,
                            job_running=(norm_status == "running"),
                        )
                    )

        # Build OOC IP summary
        ooc_summary: dict[str, Any] | None = None
        ooc_fresh_count = 0
        if ooc_infos:
            ooc_done = [o for o in ooc_infos if o["state"] == "done"]
            ooc_run = [o for o in ooc_infos if o["state"] == "active"]
            ooc_fail = [o for o in ooc_infos if o["state"] == "failed"]
            ooc_pend = [o for o in ooc_infos if o["state"] == "not_run"]
            ooc_fresh_count = sum(1 for o in ooc_infos if o.get("fresh_in_job"))
            ooc_summary = {
                "total": len(ooc_infos),
                "done": len(ooc_done),
                "running": len(ooc_run),
                "failed": len(ooc_fail),
                "pending": len(ooc_pend),
                "fresh_in_job": ooc_fresh_count,
                "active_names": [
                    o["name"].removesuffix("_synth_1") for o in ooc_run[:6]
                ],
                "failed_names": [
                    o["name"].removesuffix("_synth_1") for o in ooc_fail[:6]
                ],
            }

        synth_st = synth_info["state"] if synth_info else "not_run"
        impl_st = impl_info["state"] if impl_info else "not_run"
        if norm_status == "completed":
            # A finished job can no longer have active stages
            if synth_st == "active":
                synth_st = "done"
            if impl_st == "active":
                impl_st = "done"
            if ooc_summary and ooc_summary["running"]:
                ooc_summary["done"] += ooc_summary["running"]
                ooc_summary["running"] = 0
                ooc_summary["active_names"] = []

        # Direct log-driven flow detection for non-project / checkpoint batch jobs
        # (running, failed, cancelled, OR completed) when .runs/synth_1 & impl_1 were
        # NOT touched by this job (e.g. open_checkpoint + opt/place/route_design + write_bitstream).
        is_checkpoint_flow = intent.get("flow_mode") == "checkpoint_impl"
        log_driven_impl = False
        log_driven_synth = False
        log_parsed: dict[str, Any] | None = None
        peak_mem_mb: float | None = None
        intermediate_timing: dict[str, float] | None = None
        raw_log_path = str(item.get("log_path") or "").strip()

        if (
            source == "batch_job"
            and raw_log_path
            and (is_checkpoint_flow or (synth_st == "not_run" and impl_st == "not_run"))
        ):
            lp_cand = Path(raw_log_path)
            if lp_cand.is_file() and not _is_link_or_junction(lp_cand):
                log_parsed = parse_runme_step_timings(lp_cand)
                peak_mem_mb = log_parsed.get("peak_mem_mb")
                intermediate_timing = log_parsed.get("intermediate_timing")
                if log_parsed.get("flow") == "impl":
                    log_driven_impl = True
                    if not is_checkpoint_flow and intent.get("flow_mode") != "project":
                        is_checkpoint_flow = True
                    lp_active = str(log_parsed.get("active_step_id") or "")
                    lp_done = set(log_parsed.get("completed_step_ids") or [])
                    lp_elapsed = item.get("elapsed_sec")
                    if not isinstance(lp_elapsed, (int, float)):
                        lp_elapsed = log_parsed.get("total_sec")
                    if norm_status == "running":
                        impl_st = "done" if lp_active == "write_bitstream" else "active"
                    elif norm_status == "completed":
                        impl_st = "done"
                    else:
                        impl_st = "done" if lp_active == "write_bitstream" else "failed"
                    impl_info = {
                        "name": "checkpoint_impl (非工程流)"
                        if is_checkpoint_flow
                        else "batch_impl (vivado.log)",
                        "kind": "impl",
                        "state": impl_st,
                        "elapsed_sec": lp_elapsed,
                        "phase": (
                            f"{lp_active} · {log_parsed['active_subphase']}"
                            if lp_active and log_parsed.get("active_subphase")
                            else (
                                log_parsed.get("active_subphase")
                                or lp_active
                                or ("已完成" if impl_st == "done" else "运行中")
                            )
                        ),
                        "errors": int((item.get("diagnostics") or {}).get("errors") or 0),
                        "cw": int((item.get("diagnostics") or {}).get("critical_warnings") or 0),
                        "log_path": raw_log_path,
                        "dir_path": str(lp_cand.parent),
                        "latest_mtime": 0.0,
                        "stale_for_job": False,
                        "fresh_in_job": True,
                        "parsed": log_parsed,
                        "artifacts": [
                            str(r.get("name") or "")
                            for r in (item.get("reports") or [])
                            if isinstance(r, dict)
                            and str(r.get("name") or "").lower().endswith(
                                (".bit", ".ltx", ".bin", ".pdi")
                            )
                        ][:6],
                    }
                    if not is_checkpoint_flow and synth_st == "not_run" and "synth" in planned_set:
                        synth_st = "done"
                    if "write_bitstream" in lp_done and not impl_info["artifacts"]:
                        impl_info["artifacts"] = []
                elif log_parsed.get("flow") == "synth":
                    log_driven_synth = True
                    lp_elapsed = item.get("elapsed_sec")
                    if not isinstance(lp_elapsed, (int, float)):
                        lp_elapsed = log_parsed.get("total_sec")
                    synth_st = (
                        "active"
                        if norm_status == "running"
                        else ("done" if norm_status == "completed" else "failed")
                    )
                    synth_info = {
                        "name": "batch_synth (vivado.log)",
                        "kind": "synth",
                        "state": synth_st,
                        "elapsed_sec": lp_elapsed,
                        "phase": str(log_parsed.get("active_subphase") or "synth_design"),
                        "errors": int((item.get("diagnostics") or {}).get("errors") or 0),
                        "cw": int((item.get("diagnostics") or {}).get("critical_warnings") or 0),
                        "log_path": raw_log_path,
                        "dir_path": str(lp_cand.parent),
                        "latest_mtime": 0.0,
                        "stale_for_job": False,
                        "fresh_in_job": True,
                        "parsed": log_parsed,
                        "artifacts": [],
                    }

        # Historical batch_job fallback: when a subsequent build/GUI session overwrote
        # .runs/synth_1 & impl_1 (mtime > max_mt -> stale_for_job), recover stage completion
        # from the job's own recorded timing/utilization/phases instead of misreporting "BD only".
        inferred_from_job_log = False
        if (
            source == "batch_job"
            and norm_status == "completed"
            and synth_st == "not_run"
            and impl_st == "not_run"
            and not is_checkpoint_flow
        ):
            t_rec = item.get("timing") or {}
            u_rec = item.get("utilization") or {}
            t_ok = t_rec.get("parse_status") == "ok"
            t_stage = str(t_rec.get("stage") or "").lower()
            phase_blob = " ".join(
                [
                    str(item.get("current_phase") or ""),
                    *(
                        str(p.get("text") or "")
                        for p in (item.get("phases") or [])
                        if isinstance(p, dict)
                    ),
                ]
            ).lower()
            saw_impl_ev = (
                t_stage in {"post-route", "post-place", "impl", "routed"}
                or "route_design" in phase_blob
                or "place_design" in phase_blob
                or "opt_design" in phase_blob
                or "vector less activity propagation" in phase_blob
                or "write_bitstream" in phase_blob
                or (t_ok and not synth_only)
            )
            saw_synth_ev = (
                saw_impl_ev
                or t_stage in {"post-synth", "synth"}
                or "synth_design" in phase_blob
                or any(bool(u_rec.get(k)) for k in ("lut", "ff", "bram", "dsp"))
            )
            if saw_impl_ev:
                synth_st = "done"
                impl_st = "done"
                inferred_from_job_log = True
            elif saw_synth_ev:
                synth_st = "done"
                inferred_from_job_log = True

        # Infer bitstream stage state
        bit_artifacts = list((impl_info or {}).get("artifacts") or [])
        impl_parsed = (impl_info or {}).get("parsed") or {}
        if peak_mem_mb is None and impl_parsed.get("peak_mem_mb") is not None:
            peak_mem_mb = impl_parsed.get("peak_mem_mb")
        if intermediate_timing is None and impl_parsed.get("intermediate_timing"):
            intermediate_timing = impl_parsed.get("intermediate_timing")
        impl_done_steps = set(impl_parsed.get("completed_step_ids") or [])
        impl_active_step = str(impl_parsed.get("active_step_id") or "")
        saw_bit_in_job = inferred_from_job_log and (
            "write_bitstream"
            in " ".join(
                [
                    str(item.get("current_phase") or ""),
                    *(
                        str(p.get("text") or "")
                        for p in (item.get("phases") or [])
                        if isinstance(p, dict)
                    ),
                ]
            ).lower()
            or any(
                str(r.get("name") or "").lower().endswith((".bit", ".pdi"))
                for r in (item.get("reports") or [])
                if isinstance(r, dict)
            )
        )
        if norm_status == "running" and impl_active_step == "write_bitstream":
            bit_st = "active"
        elif (
            "write_bitstream" in impl_done_steps
            or saw_bit_in_job
            or any(a.lower().endswith((".bit", ".pdi")) for a in bit_artifacts)
        ):
            bit_st = "done"
        elif norm_status in {"failed", "cancelled"} and impl_active_step == "write_bitstream":
            bit_st = "failed"
        elif norm_status == "running" and not synth_only and (
            not planned_set or "bitstream" in planned_set
        ):
            bit_st = "pending"
        else:
            bit_st = "not_run"

        # Determine project/BD prep stage.
        # For a concrete batch job, cached OOC IP runs from an earlier build do NOT count
        # as downstream progress unless this job actually triggered OOC/synth/impl.
        has_ooc_activity_in_job = bool(
            not is_checkpoint_flow
            and ooc_summary
            and (
                ooc_summary["running"] > 0
                or (ooc_fresh_count > 0)
                or source != "batch_job"
            )
        )
        any_downstream = (
            synth_st != "not_run"
            or impl_st != "not_run"
            or bit_st in {"active", "done", "failed"}
            or has_ooc_activity_in_job
        )
        if any_downstream:
            proj_st = "done"
        elif norm_status == "running":
            proj_st = "active"
        elif norm_status in {"failed", "cancelled"}:
            proj_st = "failed"
        else:
            proj_st = "done"

        # Determine OOC stage state (omit irrelevant historical OOC IP stage on checkpoint flows)
        ooc_stage: dict[str, Any] | None = None
        if ooc_summary is not None and not is_checkpoint_flow:
            if ooc_summary["running"] > 0:
                o_st = "active"
            elif ooc_summary["failed"] > 0 and (ooc_fresh_count > 0 or source != "batch_job"):
                o_st = "failed"
            elif source == "batch_job" and not any_downstream:
                # Script never entered OOC/synth/impl during this job
                o_st = "not_run"
            elif ooc_summary["done"] >= ooc_summary["total"]:
                o_st = "done"
            elif synth_st in {"active", "done"} or impl_st in {"active", "done"}:
                o_st = "done"
            elif norm_status == "running":
                o_st = "pending"
            else:
                o_st = "not_run"
            ooc_stage = {
                "id": "ip_ooc",
                "label": "IP 预综合",
                "state": o_st,
                "detail": (
                    f"进行中 {ooc_summary['done']}/{ooc_summary['total']}"
                    if o_st == "active"
                    else (
                        f"失败 {ooc_summary['failed']} / {ooc_summary['total']}"
                        if o_st == "failed"
                        else (
                            f"未运行（已有缓存 {ooc_summary['done']}/{ooc_summary['total']}）"
                            if o_st == "not_run" and ooc_summary["done"] > 0
                            else (
                                f"{ooc_summary['done']}/{ooc_summary['total']}"
                                if o_st == "done"
                                else "待执行"
                            )
                        )
                    )
                ),
                "done": ooc_summary["done"],
                "total": ooc_summary["total"],
                "running": ooc_summary["running"],
                "failed": ooc_summary["failed"],
                "active_names": ooc_summary["active_names"],
            }

        # Normalize synth/impl states for display when job is still running
        synth_disp = (
            "pending"
            if (
                synth_st == "not_run"
                and norm_status == "running"
                and not is_checkpoint_flow
                and (not planned_set or "synth" in planned_set)
            )
            else synth_st
        )
        impl_disp = (
            "pending"
            if (
                impl_st == "not_run"
                and norm_status == "running"
                and not synth_only
                and (not planned_set or "impl" in planned_set)
            )
            else impl_st
        )

        # Build synth & impl stage details
        synth_parsed = (synth_info or {}).get("parsed") or {}
        synth_el = (synth_info or {}).get("elapsed_sec")
        if synth_disp == "active":
            s_active_id = str(synth_parsed.get("active_step_id") or "")
            s_lbl = dict(_SYNTH_SUBSTEP_LABELS).get(s_active_id, "综合中")
            s_done_n = len(synth_parsed.get("completed_step_ids") or [])
            synth_detail = f"{s_lbl} ({min(s_done_n + 1, 5)}/5)"
        elif synth_disp == "done":
            el_txt = _fmt_duration(synth_el)
            synth_detail = f"已完成{f' · {el_txt}' if el_txt else ''}"
        elif synth_disp == "failed":
            s_errs = int((synth_info or {}).get("errors") or 0)
            synth_detail = f"失败{f' ({s_errs} 错误)' if s_errs else ''}"
        elif synth_disp == "pending":
            synth_detail = "待执行"
        else:
            synth_detail = "未运行"

        impl_el = (impl_info or {}).get("elapsed_sec")
        t_obj = item.get("timing") or {}
        wns = t_obj.get("wns") if t_obj.get("wns") is not None else t_obj.get("wns_ns")
        if impl_disp == "active":
            i_lbl = dict(_IMPL_SUBSTEP_LABELS).get(impl_active_step, "实现中")
            i_done_n = len(impl_done_steps)
            impl_detail = f"{i_lbl} ({min(i_done_n + 1, 6)}/6)"
        elif impl_disp == "done":
            parts = []
            if wns is not None:
                parts.append(f"WNS {wns:+.3f} ns")
            el_txt = _fmt_duration(impl_el)
            if el_txt:
                parts.append(el_txt)
            impl_detail = " · ".join(parts) or "已完成"
        elif impl_disp == "failed":
            i_errs = int((impl_info or {}).get("errors") or 0)
            impl_detail = f"失败{f' ({i_errs} 错误)' if i_errs else ''}"
        elif impl_disp == "pending":
            impl_detail = "待执行"
        else:
            impl_detail = "未运行"

        if bit_st == "done":
            bit_detail = f"已生成 ({', '.join(bit_artifacts[:2])})" if bit_artifacts else "已生成"
        elif bit_st == "active":
            bit_detail = "生成中"
        elif bit_st == "failed":
            bit_detail = "失败"
        elif bit_st == "pending":
            bit_detail = "待执行"
        else:
            bit_detail = "未运行"

        stages = [
            {
                "id": "project",
                "label": "检查点准备" if is_checkpoint_flow else "工程与 BD",
                "state": proj_st,
                "detail": (
                    "已就绪"
                    if proj_st == "done"
                    else ("打开检查点中" if is_checkpoint_flow and proj_st == "active" else (
                        "准备中" if proj_st == "active" else "失败"
                    ))
                ),
                "planned": (not planned_set) or ("project" in planned_set),
                "log_path": raw_log_path if is_checkpoint_flow else "",
            }
        ]
        if ooc_stage is not None:
            ooc_stage["planned"] = (not planned_set) or ("ip_ooc" in planned_set)
            stages.append(ooc_stage)
        stages.extend(
            [
                {
                    "id": "synth",
                    "label": "顶层综合",
                    "state": synth_disp,
                    "detail": (
                        "复用检查点"
                        if (is_checkpoint_flow and synth_disp == "not_run")
                        else (
                            "本脚本不含"
                            if (
                                synth_disp == "not_run"
                                and planned_set
                                and "synth" not in planned_set
                            )
                            else synth_detail
                        )
                    ),
                    "planned": (not planned_set) or ("synth" in planned_set),
                    "elapsed_sec": synth_el,
                    "errors": int((synth_info or {}).get("errors") or 0),
                    "cw": int((synth_info or {}).get("cw") or 0),
                    "log_path": str((synth_info or {}).get("log_path") or ""),
                },
                {
                    "id": "impl",
                    "label": "布局布线",
                    "state": impl_disp,
                    "detail": (
                        "本脚本不含"
                        if (
                            impl_disp == "not_run"
                            and planned_set
                            and "impl" not in planned_set
                        )
                        else impl_detail
                    ),
                    "planned": (not planned_set) or ("impl" in planned_set),
                    "elapsed_sec": impl_el,
                    "wns": wns,
                    "wns_ns": wns,
                    "errors": int((impl_info or {}).get("errors") or 0),
                    "cw": int((impl_info or {}).get("cw") or 0),
                    "log_path": str((impl_info or {}).get("log_path") or ""),
                },
                {
                    "id": "bitstream",
                    "label": "生成比特流",
                    "state": bit_st,
                    "detail": (
                        "本脚本不含"
                        if (
                            bit_st == "not_run"
                            and planned_set
                            and "bitstream" not in planned_set
                        )
                        else bit_detail
                    ),
                    "planned": (not planned_set) or ("bitstream" in planned_set),
                    "artifacts": bit_artifacts,
                },
            ]
        )

        # Pick active stage & substeps
        active_stage_id = ""
        focus_flow = ""
        focus_parsed: dict[str, Any] | None = None
        focus_stage_state = ""
        failed_stage_id = ""
        failed_stage_label = ""
        failed_log_path = ""

        for st in stages:
            if st["state"] == "active":
                active_stage_id = st["id"]
                break
        for st in stages:
            if st["state"] == "failed":
                failed_stage_id = st["id"]
                failed_stage_label = st["label"]
                failed_log_path = str(st.get("log_path") or "")
                if st["id"] == "ip_ooc" and ooc_infos:
                    first_bad_ooc = next((o for o in ooc_infos if o["state"] == "failed"), None)
                    if first_bad_ooc:
                        failed_stage_label = f"IP 预综合 ({first_bad_ooc['name']})"
                        failed_log_path = first_bad_ooc.get("log_path") or ""
                break

        # If the overall job failed/cancelled while a stage was still marked "active"
        # (e.g., process killed or detached mid-place/route before .vivado.end.rst),
        # promote that active stage to "failed" instead of falsely blaming "工程与 BD".
        if norm_status in {"failed", "cancelled"} and not failed_stage_id:
            target_st = next((s for s in stages if s["state"] == "active"), None)
            if target_st is not None:
                target_st["state"] = "failed"
                failed_stage_id = target_st["id"]
                failed_stage_label = target_st["label"]
                failed_log_path = str(target_st.get("log_path") or "")
                if failed_stage_id == "impl":
                    impl_disp = "failed"
                elif failed_stage_id == "synth":
                    synth_disp = "failed"
                elif failed_stage_id == "bitstream":
                    bit_st = "failed"
                active_stage_id = ""

        focus_run_elapsed: float | None = None
        if active_stage_id == "impl" or (not active_stage_id and impl_disp in {"done", "failed"}):
            focus_flow = "impl"
            focus_parsed = impl_parsed if impl_parsed else None
            focus_stage_state = impl_disp
            focus_run_elapsed = impl_el if isinstance(impl_el, (int, float)) else None
        elif active_stage_id == "synth" or (
            not active_stage_id and synth_disp in {"done", "failed"}
        ):
            focus_flow = "synth"
            focus_parsed = synth_parsed if synth_parsed else None
            focus_stage_state = synth_disp
            focus_run_elapsed = synth_el if isinstance(synth_el, (int, float)) else None

        # Only reuse eta substeps if eta's flow matches our focused stage
        eta_match = (
            eta
            if (
                eta
                and eta.get("flow") == focus_flow
                and not log_driven_impl
                and not log_driven_synth
            )
            else None
        )
        active_substeps, active_subphase = _build_substeps_from_eta_or_parsed(
            flow=focus_flow,
            parsed=focus_parsed,
            eta=eta_match,
            stage_state=focus_stage_state,
            run_elapsed_sec=focus_run_elapsed,
        )

        # Compute honest headline, detail, and macro progress %
        progress_pct: int | None = None
        live_extras: list[str] = []
        if isinstance(intermediate_timing, dict) and intermediate_timing.get("wns") is not None:
            live_extras.append(f"中间时序 WNS {intermediate_timing['wns']:+.3f} ns")
        if isinstance(peak_mem_mb, (int, float)) and peak_mem_mb > 0:
            live_extras.append(f"峰值内存 {peak_mem_mb / 1024.0:.1f} GB")
        live_suffix = f" · {' · '.join(live_extras)}" if live_extras else ""

        if norm_status == "running":
            if active_stage_id == "project":
                headline = (
                    "正在打开检查点与插入调试核"
                    if is_checkpoint_flow
                    else "正在准备工程与 Block Design"
                )
                raw_cp = str(item.get("current_phase") or "")
                if raw_cp.startswith("[child]") and is_checkpoint_flow:
                    raw_cp = ""
                detail = (
                    (log_parsed or {}).get("active_subphase")
                    or raw_cp
                    or (
                        "加载 .dcp 检查点并连接探针"
                        if is_checkpoint_flow
                        else "读取源文件、创建或刷新工程/IP"
                    )
                ) + live_suffix
                progress_pct = 8 if is_checkpoint_flow else 5
            elif active_stage_id == "ip_ooc" and ooc_summary:
                d_n, t_n = ooc_summary["done"], ooc_summary["total"]
                headline = f"正在执行：IP 预综合 ({d_n}/{t_n})"
                act_names = ", ".join(ooc_summary["active_names"][:3])
                detail = (
                    f"活跃 IP：{act_names}"
                    + (f" 等 {ooc_summary['running']} 个" if ooc_summary["running"] > 3 else "")
                ) if act_names else f"并行综合 OOC IP（已完成 {d_n}/{t_n}）"
                progress_pct = min(22, 6 + int(round(16 * d_n / max(1, t_n))))
            elif active_stage_id == "synth":
                headline = f"正在执行：顶层综合 · {synth_detail}"
                detail = (
                    active_subphase or str((synth_info or {}).get("phase") or "synth_1 运行中")
                ) + live_suffix
                s_est: float | None = None
                if eta_match and eta_match.get("estimated_pct") is not None:
                    s_est = float(eta_match["estimated_pct"])
                elif synth_parsed:
                    s_done_cnt = len(synth_parsed.get("completed_step_ids") or [])
                    s_est = min(92.0, (s_done_cnt + 0.5) * 100.0 / 5.0)
                if synth_only:
                    base = 10
                    span = 85
                else:
                    base = 16 if ooc_fresh_count > 0 else 6
                    span = 26
                if s_est is not None:
                    cap_pct = 95 if synth_only else 34
                    progress_pct = min(cap_pct, base + int(round(span * s_est / 100.0)))
                else:
                    progress_pct = 50 if synth_only else 18
            elif active_stage_id == "impl":
                headline = f"正在执行：布局布线 · {impl_detail}"
                detail = (
                    active_subphase or str((impl_info or {}).get("phase") or "impl_1 运行中")
                ) + live_suffix
                if log_driven_impl and impl_parsed:
                    progress_pct = _estimate_log_impl_progress_pct(
                        impl_parsed,
                        has_bitstream_target=(not planned_set or "bitstream" in planned_set),
                    )
                elif eta_match and eta_match.get("estimated_pct") is not None:
                    est = float(eta_match["estimated_pct"])
                    progress_pct = min(95, 34 + int(round(58 * est / 100.0)))
                elif impl_parsed:
                    progress_pct = _estimate_log_impl_progress_pct(
                        impl_parsed,
                        has_bitstream_target=(not planned_set or "bitstream" in planned_set),
                    )
                else:
                    progress_pct = 58
            elif active_stage_id == "bitstream":
                headline = "正在生成比特流 (write_bitstream)"
                detail = (active_subphase or "写出 .bit 与调试探针 .ltx") + live_suffix
                progress_pct = 95
            else:
                if bit_st == "done":
                    headline = "比特流已生成，正在导出交付物与收尾"
                    detail = str(item.get("current_phase") or "正在写出 XSA / 报告") + live_suffix
                    progress_pct = 98
                elif impl_disp == "done":
                    headline = "布局布线已完成，正在生成报告与收尾"
                    detail = (
                        str(item.get("current_phase") or "正在提取 post-route 报告") + live_suffix
                    )
                    progress_pct = 96
                elif synth_disp == "done":
                    headline = "顶层综合已完成，正在准备布局布线"
                    detail = str(item.get("current_phase") or "等待 impl_1 启动") + live_suffix
                    progress_pct = 36
                elif ooc_summary and ooc_summary.get("done", 0) > 0 and ooc_summary.get("total", 0):
                    d_n, t_n = ooc_summary["done"], ooc_summary["total"]
                    headline = f"IP 预综合 ({d_n}/{t_n})，正在进入顶层综合"
                    detail = str(item.get("current_phase") or "等待 synth_1 启动") + live_suffix
                    progress_pct = max(20, int(eta.get("estimated_pct") or 20))
                else:
                    headline = "Vivado 批处理运行中"
                    detail = str(item.get("current_phase") or "等待下一阶段启动") + live_suffix
                    progress_pct = eta.get("estimated_pct") if eta else 15
        elif norm_status in {"failed", "cancelled"}:
            stage_labels = {s["id"]: s["label"] for s in stages}
            fallback_id = (
                "bitstream"
                if bit_st == "failed"
                else (
                    "impl"
                    if impl_disp == "failed"
                    else ("synth" if synth_disp == "failed" else "project")
                )
            )
            f_id = failed_stage_id or fallback_id
            f_lbl = failed_stage_label or stage_labels.get(f_id, "批处理脚本")
            failed_step_hint = (
                impl_active_step
                if f_id in {"impl", "bitstream"}
                else (
                    str((log_parsed or {}).get("last_cmd") or "")
                    if f_id == "project"
                    else str(synth_parsed.get("active_step_id") or "")
                )
            )
            exit_hex_hdr, crash_cat_hdr, _ = _decode_crash_exit_code(item.get("exit_code"))
            loc_hdr = f"{f_lbl} · {failed_step_hint}" if failed_step_hint else f_lbl
            raw_err_msg = str(item.get("error_message") or "")
            is_detached_hdr = (
                not exit_hex_hdr
                and not crash_cat_hdr
                and int((item.get("diagnostics") or {}).get("errors") or 0) == 0
                and ("脱离托管" in raw_err_msg or "监控中断" in raw_err_msg)
            )
            if norm_status == "cancelled":
                headline = f"任务已取消（停在 {loc_hdr}）"
            elif is_detached_hdr:
                headline = f"构建会话在「{loc_hdr}」中断（宿主重启脱离托管）"
            elif crash_cat_hdr == "windows_heap_oom":
                headline = f"构建在「{loc_hdr}」发生 0xC0000374 堆/内存崩溃"
            elif exit_hex_hdr:
                headline = f"构建在「{loc_hdr}」异常崩溃 ({exit_hex_hdr})"
            else:
                headline = f"构建在「{loc_hdr}」阶段失败"
            detail = (
                (
                    f"停在 {active_subphase}" + live_suffix
                    if active_subphase
                    else str(item.get("error_message") or "请查看下方问题诊断与出错日志")
                )
            )
            active_stage_id = f_id
        else:
            # Completed — ALWAYS state accurately WHICH stages actually finished!
            if bit_st == "done":
                headline = (
                    "已完成：检查点实现 + 比特流"
                    if is_checkpoint_flow
                    else "已完成：综合 + 布局布线 + 比特流"
                )
                detail = (
                    f"产物：{', '.join(bit_artifacts[:3])}"
                    + (f" · WNS {wns:+.3f} ns" if wns is not None else "")
                )
                progress_pct = 100
            elif impl_disp == "done":
                headline = (
                    "已完成：检查点布局布线"
                    if is_checkpoint_flow
                    else "已完成：综合 + 布局布线 (impl_1)"
                )
                detail = (
                    (f"WNS {wns:+.3f} ns · " if wns is not None else "")
                    + "比特流未生成"
                )
                progress_pct = 100
            elif synth_disp == "done":
                headline = "已完成：顶层综合 (synth_1)"
                detail = (
                    "布局布线与比特流未运行"
                    + ("（仅综合模式）" if synth_only else "")
                )
                progress_pct = 100
            elif (
                ooc_stage is not None
                and ooc_stage["state"] == "done"
                and ooc_summary
                and ooc_summary["done"] > 0
            ):
                headline = f"已完成：IP 预综合 ({ooc_summary['done']}/{ooc_summary['total']})"
                detail = "顶层综合、布局布线与比特流未运行"
                progress_pct = 100
            else:
                headline = (
                    "已完成：检查点脚本"
                    if is_checkpoint_flow
                    else "已完成：工程与 BD 脚本"
                )
                detail = str(item.get("current_phase") or "仅执行工程/BD 维护，未启动综合与实现")
                progress_pct = 100

        # Build compact Design Runs list (for checkpoint/non-project flows show live vivado.log
        # execution instead of stale untouched .runs/synth_1 & impl_1!)
        now_sub_ts = time.time()

        def _active_started_at(
            st: str, raw_st: Any, el_val: Any
        ) -> float | None:
            if st != "active":
                return None
            if isinstance(raw_st, (int, float)) and raw_st > 0:
                return round(float(raw_st), 3)
            if isinstance(el_val, (int, float)) and el_val >= 0:
                return round(now_sub_ts - float(el_val), 3)
            return None

        sub_runs: list[dict[str, Any]] = []
        if is_checkpoint_flow or log_driven_impl or log_driven_synth:
            active_info = (
                impl_info
                if log_driven_impl
                else (synth_info if log_driven_synth else None)
            )
            if active_info is not None:
                a_state = impl_disp if active_info["kind"] == "impl" else synth_disp
                sub_runs.append(
                    {
                        "name": active_info["name"],
                        "kind": active_info["kind"],
                        "state": a_state,
                        "phase": active_info["phase"] or (active_subphase or impl_detail),
                        "elapsed_sec": active_info["elapsed_sec"],
                        "started_at": _active_started_at(
                            a_state,
                            active_info.get("started_at") or item.get("started_at"),
                            active_info["elapsed_sec"],
                        ),
                        "errors": active_info["errors"],
                        "cw": active_info["cw"],
                        "log_path": active_info["log_path"],
                    }
                )
            elif raw_log_path:
                cp_state = (
                    "active"
                    if norm_status == "running"
                    else ("done" if norm_status == "completed" else "failed")
                )
                sub_runs.append(
                    {
                        "name": "checkpoint_script (vivado.log)",
                        "kind": "impl",
                        "state": cp_state,
                        "phase": (log_parsed or {}).get("active_subphase")
                        or (log_parsed or {}).get("last_cmd")
                        or "执行检查点脚本",
                        "elapsed_sec": item.get("elapsed_sec"),
                        "started_at": _active_started_at(
                            cp_state, item.get("started_at"), item.get("elapsed_sec")
                        ),
                        "errors": int((item.get("diagnostics") or {}).get("errors") or 0),
                        "cw": int((item.get("diagnostics") or {}).get("critical_warnings") or 0),
                        "log_path": raw_log_path,
                    }
                )
        else:
            # Strictly ordered top-to-bottom by real Vivado execution sequence:
            # 1) IP OOC pre-synthesis (summary + any active/failed IPs sorted alphabetically)
            # 2) synth_1 (top synthesis)
            # 3) impl_1 (place/route/bitstream)
            if ooc_stage is not None and ooc_summary is not None:
                ooc_errs = sum(int(o.get("errors") or 0) for o in ooc_infos)
                ooc_cws = sum(int(o.get("cw") or 0) for o in ooc_infos)
                first_attn_ooc = next(
                    (o for o in ooc_infos if o["state"] in {"failed", "active"}),
                    None,
                )
                sub_runs.append(
                    {
                        "name": f"IP 预综合 (OOC {ooc_summary['done']}/{ooc_summary['total']})",
                        "kind": "ooc",
                        "state": ooc_stage["state"],
                        "phase": ooc_stage["detail"],
                        "elapsed_sec": None,
                        "started_at": None,
                        "errors": ooc_errs,
                        "cw": ooc_cws,
                        "log_path": (first_attn_ooc or {}).get("log_path", ""),
                    }
                )
                # Expand only currently running / failed OOC IPs in stable alphabetical order
                # (never reshuffle completed historical OOC runs by mtime!)
                attn_oocs = sorted(
                    (o for o in ooc_infos if o["state"] in {"failed", "active"}),
                    key=lambda o: (0 if o["state"] == "failed" else 1, o["name"].lower()),
                )
                for o in attn_oocs[:6]:
                    o_state = (
                        "failed"
                        if (norm_status in {"failed", "cancelled"} and o["state"] == "active")
                        else o["state"]
                    )
                    sub_runs.append(
                        {
                            "name": f"  └ {o['name']}",
                            "kind": "ooc",
                            "state": o_state,
                            "phase": o["phase"] or ("失败" if o_state == "failed" else "综合中"),
                            "elapsed_sec": o["elapsed_sec"],
                            "started_at": _active_started_at(
                                o_state, o.get("started_at"), o["elapsed_sec"]
                            ),
                            "errors": o["errors"],
                            "cw": o["cw"],
                            "log_path": o["log_path"],
                        }
                    )

            for main_info, default_name, kind_lbl in (
                (synth_info, "synth_1", "synth"),
                (impl_info, "impl_1", "impl"),
            ):
                if main_info is not None:
                    fallback_phase = synth_detail if kind_lbl == "synth" else impl_detail
                    m_state = synth_disp if kind_lbl == "synth" else impl_disp
                    if norm_status in {"failed", "cancelled"} and m_state == "active":
                        m_state = "failed"
                    sub_runs.append(
                        {
                            "name": main_info["name"],
                            "kind": kind_lbl,
                            "state": m_state,
                            "phase": main_info["phase"] or fallback_phase,
                            "elapsed_sec": main_info["elapsed_sec"],
                            "started_at": _active_started_at(
                                m_state, main_info.get("started_at"), main_info["elapsed_sec"]
                            ),
                            "errors": main_info["errors"],
                            "cw": main_info["cw"],
                            "log_path": main_info["log_path"],
                        }
                    )
                else:
                    is_pending_main = norm_status == "running" and (
                        kind_lbl == "synth" or not synth_only
                    )
                    sub_runs.append(
                        {
                            "name": default_name,
                            "kind": kind_lbl,
                            "state": "pending" if is_pending_main else "not_run",
                            "phase": "待执行" if is_pending_main else "未运行",
                            "elapsed_sec": None,
                            "started_at": None,
                            "errors": 0,
                            "cw": 0,
                            "log_path": "",
                        }
                    )

        prob_stage_id = failed_stage_id or active_stage_id or "project"
        prob_failed_step = (
            impl_active_step
            if prob_stage_id in {"impl", "bitstream"}
            else (
                str((log_parsed or {}).get("last_cmd") or "")
                if prob_stage_id == "project"
                else str(synth_parsed.get("active_step_id") or "")
            )
        )
        problem = _build_problem(
            status=norm_status,
            stage_id=prob_stage_id,
            stage_label=failed_stage_label or (
                dict((s["id"], s["label"]) for s in stages).get(active_stage_id, "构建脚本")
            ),
            item=item,
            failed_log_path=(
                failed_log_path
                or (raw_log_path if (is_checkpoint_flow or log_driven_impl) else "")
            ),
            failed_step=prob_failed_step,
            failed_subphase=active_subphase,
            peak_mem_mb=peak_mem_mb,
            intent=intent,
        )

        # Compute true end-to-end build duration:
        # - For normal batch_job (running/completed/cancelled/failed), job wall-clock
        #   (finished_at - started_at) captures BD/IP OOC/synth/impl/XSA end-to-end and
        #   never jumps backward on completion.
        # - For detached orphan batch jobs (whose finished_at may have been stamped hours
        #   later on restart), bound duration by real run/log timestamps instead.
        # - For GUI/remote sessions & offline inspected dirs, sum synth_1 + impl_1 so a
        #   9-hour GUI uptime never masquerades as build duration.
        build_el_parts = [
            float(v)
            for v in (synth_el, impl_el)
            if isinstance(v, (int, float)) and v >= 0
        ]
        runs_sum: float | None = round(sum(build_el_parts), 1) if build_el_parts else None
        build_elapsed_sec: float | None = runs_sum
        timing_source = "runs_sum"
        is_detached_job = bool(
            norm_status == "failed"
            and (
                (isinstance(problem, dict) and problem.get("category") == "detached")
                or "脱离托管" in str(item.get("error_message") or "")
                or "监控中断" in str(item.get("error_message") or "")
            )
        )
        if source == "batch_job":
            job_el = item.get("elapsed_sec")
            if is_detached_job:
                orphan_log_el: float | None = None
                if raw_log_path and isinstance(started_at, (int, float)) and started_at > 0:
                    with contextlib.suppress(OSError):
                        lp_mt = Path(raw_log_path).stat().st_mtime
                        if lp_mt >= started_at:
                            orphan_log_el = round(lp_mt - started_at, 1)
                cands = [v for v in (runs_sum, orphan_log_el) if v is not None]
                if cands:
                    build_elapsed_sec = round(max(cands), 1)
                elif isinstance(job_el, (int, float)) and job_el >= 0:
                    build_elapsed_sec = round(float(job_el), 1)
            elif isinstance(job_el, (int, float)) and job_el >= 0:
                build_elapsed_sec = round(max(float(job_el), float(runs_sum or 0.0)), 1)
                timing_source = "wall_clock"

        duration_breakdown: dict[str, Any] | None = None
        if isinstance(build_elapsed_sec, (int, float)) and build_elapsed_sec >= 0:
            s_sec = (
                round(float(synth_el), 1)
                if isinstance(synth_el, (int, float)) and synth_el > 0
                else None
            )
            i_sec = (
                round(float(impl_el), 1)
                if isinstance(impl_el, (int, float)) and impl_el > 0
                else None
            )
            core_sum = (s_sec or 0.0) + (i_sec or 0.0)
            other_raw = round(max(0.0, float(build_elapsed_sec) - core_sum), 1)
            other_sec = (
                other_raw
                if (timing_source == "wall_clock" and core_sum > 0 and other_raw >= 5.0)
                else None
            )
            duration_breakdown = {
                "total_sec": build_elapsed_sec,
                "synth_sec": s_sec,
                "impl_sec": i_sec,
                "other_sec": other_sec,
                "timing_source": timing_source,
            }

        # Extract live log tail directly from whichever child run (or parent vivado.log)
        # is actively writing right now, so Live Agent Card never stalls on quiet parent logs.
        live_log_tail: list[dict[str, Any]] = []
        live_log_source = ""
        if norm_status == "running":
            live_candidates: list[tuple[str, str]] = []
            if active_stage_id in {"impl", "bitstream"} and (impl_info or {}).get("log_path"):
                lp_s = str(impl_info["log_path"])
                lbl_s = (
                    "vivado.log"
                    if (is_checkpoint_flow or log_driven_impl)
                    else f"{impl_info.get('name', 'impl_1')}/runme.log"
                )
                live_candidates.append((lp_s, lbl_s))
            elif active_stage_id == "synth" and (synth_info or {}).get("log_path"):
                lp_s = str(synth_info["log_path"])
                lbl_s = (
                    "vivado.log"
                    if log_driven_synth
                    else f"{synth_info.get('name', 'synth_1')}/runme.log"
                )
                live_candidates.append((lp_s, lbl_s))
            elif active_stage_id == "ip_ooc":
                act_oocs = [
                    o for o in ooc_infos if o.get("state") == "active" and o.get("log_path")
                ]
                act_oocs.sort(key=lambda o: float(o.get("latest_mtime") or 0.0), reverse=True)
                if act_oocs:
                    live_candidates.append(
                        (str(act_oocs[0]["log_path"]), f"{act_oocs[0]['name']}/runme.log")
                    )
            if raw_log_path:
                live_candidates.append((raw_log_path, Path(raw_log_path).name))
            for cand_path, cand_src in live_candidates:
                lines = _extract_live_log_tail(cand_path, max_lines=5)
                if lines:
                    live_log_tail = lines
                    live_log_source = cand_src
                    break

        return {
            "scope": "checkpoint" if is_checkpoint_flow else "project",
            "status": norm_status,
            "headline": headline,
            "detail": detail,
            "active_stage_id": active_stage_id,
            "progress_pct": progress_pct,
            "synth_only_intent": synth_only,
            "build_elapsed_sec": build_elapsed_sec,
            "duration_breakdown": duration_breakdown,
            "peak_mem_mb": peak_mem_mb,
            "intermediate_timing": intermediate_timing,
            "stages": stages,
            "active_substeps": active_substeps,
            "active_subphase": active_subphase,
            "live_log_tail": live_log_tail,
            "live_log_source": live_log_source,
            "ooc_summary": None if is_checkpoint_flow else ooc_summary,
            "sub_runs": sub_runs,
            "problem": problem,
            "intent": intent,
        }

    # Case 3: Generic batch Tcl / single run without discovered project .runs
    substeps, subphase = _build_substeps_from_eta_or_parsed(
        flow=str((eta or {}).get("flow") or "batch"),
        parsed=None,
        eta=eta,
        stage_state="active" if norm_status == "running" else norm_status,
    )
    active_sub = next((s for s in substeps if s["state"] == "active"), None)
    if norm_status == "running":
        headline = (
            f"正在执行：{active_sub['label']}"
            if active_sub
            else "Vivado 批处理脚本执行中"
        )
        detail = subphase or str(item.get("current_phase") or "等待日志输出")
    elif norm_status == "completed":
        flow_lbl = (eta or {}).get("flow_label") or "批处理任务"
        headline = f"已完成：{flow_lbl}"
        el_txt = _fmt_duration(item.get("elapsed_sec"))
        detail = f"执行成功{f' · 耗时 {el_txt}' if el_txt else ''}"
    else:
        headline = "批处理任务失败" if norm_status == "failed" else "批处理任务已取消"
        detail = str(item.get("error_message") or "请查看诊断与日志")

    problem = _build_problem(
        status=norm_status,
        stage_id="batch",
        stage_label=(active_sub["label"] if active_sub else "批处理脚本"),
        item=item,
    )
    gen_live_tail = (
        _extract_live_log_tail(item.get("log_path"), max_lines=5)
        if norm_status == "running"
        else []
    )
    gen_live_src = (
        Path(str(item.get("log_path"))).name
        if (gen_live_tail and item.get("log_path"))
        else ""
    )
    return {
        "scope": "batch",
        "status": norm_status,
        "headline": headline,
        "detail": detail,
        "active_stage_id": active_sub["id"] if active_sub else "",
        "progress_pct": (eta or {}).get("estimated_pct"),
        "synth_only_intent": synth_only,
        "stages": [],
        "active_substeps": substeps,
        "active_subphase": subphase,
        "live_log_tail": gen_live_tail,
        "live_log_source": gen_live_src,
        "ooc_summary": None,
        "sub_runs": [],
        "problem": problem,
        "intent": intent,
    }

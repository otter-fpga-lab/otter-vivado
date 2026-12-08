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
        except OSError:
            source = "inferred"

    if synth_only_flag:
        has_bit = False
        has_impl = False
        has_synth = True

    xsa_suffix = " + 导出 XSA" if has_xsa else ""
    if has_bit:
        res = {
            "target_stage": "bitstream",
            "target_label": f"综合 → 布局布线 → 生成比特流{xsa_suffix}",
            "planned_stages": ["project", "ip_ooc", "synth", "impl", "bitstream"],
            "has_xsa": has_xsa,
            "script_name": script_name,
            "source": source,
        }
    elif has_impl:
        res = {
            "target_stage": "impl",
            "target_label": f"综合 → 布局布线{xsa_suffix}",
            "planned_stages": ["project", "ip_ooc", "synth", "impl"],
            "has_xsa": has_xsa,
            "script_name": script_name,
            "source": source,
        }
    elif has_synth:
        res = {
            "target_stage": "synth",
            "target_label": f"仅顶层综合 (synth_1){xsa_suffix}",
            "planned_stages": ["project", "ip_ooc", "synth"],
            "has_xsa": has_xsa,
            "script_name": script_name,
            "source": source,
        }
    elif has_xsa:
        res = {
            "target_stage": "project",
            "target_label": "导出硬件平台 (.xsa)",
            "planned_stages": ["project"],
            "has_xsa": True,
            "script_name": script_name,
            "source": source,
        }
    elif has_proj:
        res = {
            "target_stage": "project",
            "target_label": "工程 / BD / IP 维护脚本",
            "planned_stages": ["project"],
            "has_xsa": False,
            "script_name": script_name,
            "source": source,
        }
    elif has_report:
        res = {
            "target_stage": "project",
            "target_label": "报告导出与检查脚本",
            "planned_stages": ["project"],
            "has_xsa": False,
            "script_name": script_name,
            "source": source,
        }
    else:
        res = {
            "target_stage": "unknown",
            "target_label": f"Tcl 脚本 ({script_name})" if script_name else "Vivado 工程构建",
            "planned_stages": [],
            "has_xsa": False,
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
            info["elapsed_sec"] = parsed["total_sec"]
        elif elapsed_sec is None and parsed.get("latest_log_elapsed_sec") is not None:
            info["elapsed_sec"] = parsed["latest_log_elapsed_sec"]
        if parsed.get("has_error") and state != "active":
            info["state"] = "failed"
        elif parsed.get("is_completed") and not parsed.get("has_error") and state != "active":
            info["state"] = "done"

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
) -> tuple[list[dict[str, Any]], str]:
    """Build crisp substep list for the active or focused synth/impl run."""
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
            out.append(
                {
                    "id": str(s.get("id") or ""),
                    "label": str(s.get("label") or s.get("id") or ""),
                    "state": st,
                    "sec": sec_val,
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
    out = []
    for sid, label in specs:
        if sid in done_ids:
            st = "done"
        elif sid == active_id:
            st = "failed" if stage_state == "failed" else "active"
        else:
            st = "pending"
        out.append(
            {
                "id": sid,
                "label": label,
                "state": st,
                "sec": done_sec.get(sid),
            }
        )
    return out, str(parsed.get("active_subphase") or "")


def _build_problem(
    *,
    status: str,
    stage_id: str,
    stage_label: str,
    item: dict[str, Any],
    failed_log_path: str = "",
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

    # 3. Fallback to forensics / error_message / primary vivado.log
    if not message:
        forensics = item.get("forensics")
        if isinstance(forensics, dict) and forensics.get("reason"):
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

    if not message:
        message = "构建异常中止，请查看对应阶段日志定位具体错误。"

    if is_failed:
        summary = (
            f"在「{stage_label}」阶段失败"
            + (f"（共 {errors} 处错误）" if errors > 0 else "")
        )
    else:
        summary = f"检测到 {errors} 处错误（{stage_label}）"

    return {
        "stage_id": stage_id,
        "stage_label": stage_label,
        "summary": summary,
        "code": code,
        "message": message,
        "file_hint": file_hint,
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

        # Historical batch_job fallback: when a subsequent build/GUI session overwrote
        # .runs/synth_1 & impl_1 (mtime > max_mt -> stale_for_job), recover stage completion
        # from the job's own recorded timing/utilization/phases instead of misreporting "BD only".
        inferred_from_job_log = False
        if (
            source == "batch_job"
            and norm_status == "completed"
            and synth_st == "not_run"
            and impl_st == "not_run"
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
        if impl_st == "active" and impl_active_step == "write_bitstream":
            bit_st = "active"
        elif (
            "write_bitstream" in impl_done_steps
            or saw_bit_in_job
            or any(a.lower().endswith((".bit", ".pdi")) for a in bit_artifacts)
        ):
            bit_st = "done"
        elif impl_st == "failed" and impl_active_step == "write_bitstream":
            bit_st = "failed"
        elif norm_status == "running" and not synth_only:
            bit_st = "pending"
        else:
            bit_st = "not_run"

        # Determine project/BD prep stage.
        # For a concrete batch job, cached OOC IP runs from an earlier build do NOT count
        # as downstream progress unless this job actually triggered OOC/synth/impl.
        has_ooc_activity_in_job = bool(
            ooc_summary
            and (
                ooc_summary["running"] > 0
                or (ooc_fresh_count > 0)
                or source != "batch_job"
            )
        )
        any_downstream = (
            synth_st != "not_run"
            or impl_st != "not_run"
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

        # Determine OOC stage state
        ooc_stage: dict[str, Any] | None = None
        if ooc_summary is not None:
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
            if (synth_st == "not_run" and norm_status == "running")
            else synth_st
        )
        impl_disp = (
            "pending"
            if (impl_st == "not_run" and norm_status == "running" and not synth_only)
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
                "label": "工程与 BD",
                "state": proj_st,
                "detail": (
                    "已就绪"
                    if proj_st == "done"
                    else ("准备中" if proj_st == "active" else "失败")
                ),
                "planned": (not planned_set) or ("project" in planned_set),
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
                        "本脚本不含"
                        if (
                            synth_disp == "not_run"
                            and planned_set
                            and "synth" not in planned_set
                        )
                        else synth_detail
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

        if active_stage_id == "impl" or (not active_stage_id and impl_disp in {"done", "failed"}):
            focus_flow = "impl"
            focus_parsed = impl_parsed if impl_parsed else None
            focus_stage_state = impl_disp
        elif active_stage_id == "synth" or (
            not active_stage_id and synth_disp in {"done", "failed"}
        ):
            focus_flow = "synth"
            focus_parsed = synth_parsed if synth_parsed else None
            focus_stage_state = synth_disp

        # Only reuse eta substeps if eta's flow matches our focused stage
        eta_match = eta if (eta and eta.get("flow") == focus_flow) else None
        active_substeps, active_subphase = _build_substeps_from_eta_or_parsed(
            flow=focus_flow,
            parsed=focus_parsed,
            eta=eta_match,
            stage_state=focus_stage_state,
        )

        # Compute honest headline, detail, and macro progress %
        progress_pct: int | None = None
        if norm_status == "running":
            if active_stage_id == "project":
                headline = "正在准备工程与 Block Design"
                detail = str(item.get("current_phase") or "读取源文件、创建或刷新工程/IP")
                progress_pct = 5
            elif active_stage_id == "ip_ooc" and ooc_summary:
                d_n, t_n = ooc_summary["done"], ooc_summary["total"]
                headline = f"正在执行：IP 预综合 ({d_n}/{t_n})"
                act_names = ", ".join(ooc_summary["active_names"][:3])
                detail = (
                    f"活跃 IP：{act_names}"
                    + (f" 等 {ooc_summary['running']} 个" if ooc_summary["running"] > 3 else "")
                ) if act_names else f"并行综合 OOC IP（已完成 {d_n}/{t_n}）"
                progress_pct = min(45, 8 + int(round(35 * d_n / max(1, t_n))))
            elif active_stage_id == "synth":
                headline = f"正在执行：顶层综合 · {synth_detail}"
                detail = active_subphase or str((synth_info or {}).get("phase") or "synth_1 运行中")
                if eta_match and eta_match.get("estimated_pct") is not None:
                    base = 40 if ooc_summary else 10
                    span = 55 if synth_only else 35
                    est = float(eta_match["estimated_pct"])
                    progress_pct = min(98, base + int(round(span * est / 100.0)))
                else:
                    progress_pct = 55 if ooc_summary else 30
            elif active_stage_id == "impl":
                headline = f"正在执行：布局布线 · {impl_detail}"
                detail = active_subphase or str((impl_info or {}).get("phase") or "impl_1 运行中")
                if eta_match and eta_match.get("estimated_pct") is not None:
                    est = float(eta_match["estimated_pct"])
                    progress_pct = min(98, 55 + int(round(40 * est / 100.0)))
                else:
                    progress_pct = 70
            elif active_stage_id == "bitstream":
                headline = "正在生成比特流 (write_bitstream)"
                detail = active_subphase or "写出 .bit 与调试探针 .ltx"
                progress_pct = 95
            else:
                headline = "Vivado 批处理运行中"
                detail = str(item.get("current_phase") or "等待下一阶段启动")
                progress_pct = eta.get("estimated_pct") if eta else 15
        elif norm_status in {"failed", "cancelled"}:
            stage_labels = {s["id"]: s["label"] for s in stages}
            fallback_id = (
                "impl"
                if impl_disp == "failed"
                else ("synth" if synth_disp == "failed" else "project")
            )
            f_id = failed_stage_id or fallback_id
            f_lbl = failed_stage_label or stage_labels.get(f_id, "批处理脚本")
            headline = (
                f"任务已取消（停在 {f_lbl}）"
                if norm_status == "cancelled"
                else f"构建在「{f_lbl}」阶段失败"
            )
            detail = str(item.get("error_message") or "请查看下方问题诊断与出错日志")
            active_stage_id = f_id
        else:
            # Completed — ALWAYS state accurately WHICH stages actually finished!
            if bit_st == "done":
                headline = "已完成：综合 + 布局布线 + 比特流"
                detail = (
                    f"产物：{', '.join(bit_artifacts[:3])}"
                    + (f" · WNS {wns:+.3f} ns" if wns is not None else "")
                )
                progress_pct = 100
            elif impl_disp == "done":
                headline = "已完成：综合 + 布局布线 (impl_1)"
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
                headline = "已完成：工程与 BD 脚本"
                detail = str(item.get("current_phase") or "仅执行工程/BD 维护，未启动综合与实现")
                progress_pct = 100

        # Build compact Design Runs list (synth_1, impl_1, plus active/failed OOC runs)
        sub_runs: list[dict[str, Any]] = []
        for main_info, default_name, kind_lbl in (
            (synth_info, "synth_1", "synth"),
            (impl_info, "impl_1", "impl"),
        ):
            if main_info is not None:
                fallback_phase = synth_detail if kind_lbl == "synth" else impl_detail
                sub_runs.append(
                    {
                        "name": main_info["name"],
                        "kind": kind_lbl,
                        "state": synth_disp if kind_lbl == "synth" else impl_disp,
                        "phase": main_info["phase"] or fallback_phase,
                        "elapsed_sec": main_info["elapsed_sec"],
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
                        "errors": 0,
                        "cw": 0,
                        "log_path": "",
                    }
                )
        # Prioritize failed -> active -> recent done OOC runs (cap at 10 OOC rows)
        ooc_ordered = sorted(
            ooc_infos,
            key=lambda o: (
                0 if o["state"] == "failed" else (1 if o["state"] == "active" else 2),
                -(o.get("latest_mtime") or 0.0),
            ),
        )
        for o in ooc_ordered[:10]:
            sub_runs.append(
                {
                    "name": o["name"],
                    "kind": "ooc",
                    "state": o["state"],
                    "phase": o["phase"] or ("已完成" if o["state"] == "done" else "运行中"),
                    "elapsed_sec": o["elapsed_sec"],
                    "errors": o["errors"],
                    "cw": o["cw"],
                    "log_path": o["log_path"],
                }
            )

        problem = _build_problem(
            status=norm_status,
            stage_id=failed_stage_id or active_stage_id or "project",
            stage_label=failed_stage_label or (
                dict((s["id"], s["label"]) for s in stages).get(active_stage_id, "构建脚本")
            ),
            item=item,
            failed_log_path=failed_log_path,
        )

        # Compute true build elapsed from synth_1 + impl_1 when available
        # (prevents 9-hour GUI session uptime from masquerading as build duration!)
        build_el_parts = [
            float(v)
            for v in (synth_el, impl_el)
            if isinstance(v, (int, float)) and v >= 0
        ]
        build_elapsed_sec: float | None = (
            round(sum(build_el_parts), 1) if build_el_parts else None
        )

        return {
            "scope": "project",
            "status": norm_status,
            "headline": headline,
            "detail": detail,
            "active_stage_id": active_stage_id,
            "progress_pct": progress_pct,
            "synth_only_intent": synth_only,
            "build_elapsed_sec": build_elapsed_sec,
            "stages": stages,
            "active_substeps": active_substeps,
            "active_subphase": active_subphase,
            "ooc_summary": ooc_summary,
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
        "ooc_summary": None,
        "sub_runs": [],
        "problem": problem,
        "intent": intent,
    }

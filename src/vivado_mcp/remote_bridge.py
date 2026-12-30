"""远程 Linux Vivado 构建桥接层：统一服务于 MCP 工具、18765 桌面控制台与 CLI。

设计原则：
- **绝不阻塞控制台热路径**：控制台每秒轮询时只读本地 ``remote_builds.json`` 与配置缓存
  （<5 ms）；真正的 SSH 探测、状态刷新与日志拉取走显式动作或带 5s 节流的后台异步任务。
- **复用于现有核心**：所有传输、排队、构建与取回逻辑复用 ``vivado_mcp.remote_build.core``，
  不重造 SSH/SMB/Tar 管道。
- **未配置零报错**：用户尚未创建 ``config/remote-hosts.local.json`` 时优雅返回引导信息。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from vivado_mcp.preflight import blocked_payload, run_preflight, warnings_brief
from vivado_mcp.project_layout import user_cache_root
from vivado_mcp.remote_build import core as rcore
from vivado_mcp.shared_registry import detect_client_source

_STORE_LOCK = threading.Lock()
_PROBE_CACHE_LOCK = threading.Lock()
_POLL_LOCK = threading.Lock()
_PROBE_CACHE: dict[str, dict[str, Any]] = {}
_BG_POLL_INFLIGHT: set[str] = set()
_MAX_TRACKED_BUILDS = 50
_ACTIVE_REMOTE_STATES = frozenset({"STARTING", "QUEUED", "RUNNING", "PACKAGING"})
_DEFAULT_POLL_INTERVAL_SEC = 5.0
_MAX_BG_POLL_CONCURRENCY = 3
_MAX_POLL_BACKOFF_SEC = 300.0

_RE_MARKER_STAGE = re.compile(r"^REMOTE_BUILD_([A-Z0-9_]+)(?:\s+(.*))?$")
_RE_PHASE_LINE = re.compile(
    r"(?:Phase\s+\d+(?:\.\d+)?\b[^|\r\n]*|Starting\s+[^:\r\n]+|Command:\s+\S+|"
    r"synth_design completed|place_design completed|route_design completed|"
    r"write_bitstream completed|REMOTE_BUILD_[A-Z0-9_]+[^\r\n]*)",
    re.IGNORECASE,
)


def default_remote_config_path() -> Path:
    """解析远程主机配置文件路径（环境变量 > 仓库 config > 用户缓存）。"""
    env_raw = os.environ.get("OTTER_VIVADO_REMOTE_CONFIG", "").strip().strip('"')
    if env_raw:
        return Path(env_raw).expanduser()
    repo_candidate = rcore.DEFAULT_CONFIG
    if repo_candidate.is_file():
        return repo_candidate
    cache_candidate = user_cache_root() / "remote-hosts.local.json"
    if cache_candidate.is_file():
        return cache_candidate
    return repo_candidate


def default_remote_store_path() -> Path:
    return user_cache_root() / "remote_builds.json"


def _atomic_write_json(target: Path, payload: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


def _load_store(store_path: Path | None = None) -> dict[str, Any]:
    path = store_path or default_remote_store_path()
    with _STORE_LOCK:
        if not path.is_file():
            return {"version": 1, "builds": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "builds": []}
        if not isinstance(data, dict) or not isinstance(data.get("builds"), list):
            return {"version": 1, "builds": []}
        return data


def _upsert_store_record(record: dict[str, Any], store_path: Path | None = None) -> dict[str, Any]:
    path = store_path or default_remote_store_path()
    handle = str(record.get("handle") or "").strip()
    if not handle:
        raise ValueError("remote build record 缺少 handle")
    with _STORE_LOCK:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                builds = list(data.get("builds") or []) if isinstance(data, dict) else []
            except (OSError, json.JSONDecodeError):
                builds = []
        else:
            builds = []
        merged: dict[str, Any] | None = None
        new_builds: list[dict[str, Any]] = []
        for item in builds:
            if isinstance(item, dict) and item.get("handle") == handle:
                merged = {**item, **record}
                new_builds.append(merged)
            elif isinstance(item, dict):
                new_builds.append(item)
        if merged is None:
            merged = dict(record)
            new_builds.insert(0, merged)
        new_builds.sort(
            key=lambda it: float(it.get("updated_at") or it.get("submitted_at") or 0.0),
            reverse=True,
        )
        new_builds = new_builds[:_MAX_TRACKED_BUILDS]
        _atomic_write_json(path, {"version": 1, "builds": new_builds})
        return merged


def _get_store_record(handle: str, store_path: Path | None = None) -> dict[str, Any] | None:
    target = str(handle or "").strip()
    if not target:
        return None
    for item in _load_store(store_path).get("builds") or []:
        if isinstance(item, dict) and item.get("handle") == target:
            return dict(item)
    return None


def _load_optional_config(
    config_path: Path | str | None = None,
) -> tuple[dict[str, Any] | None, Path, str]:
    path = Path(config_path).expanduser() if config_path else default_remote_config_path()
    if not path.is_file():
        return None, path, ""
    try:
        return rcore.load_config(path), path, ""
    except rcore.CliError as exc:
        return None, path, str(exc)


def get_default_remote_host(config_path: Path | str | None = None) -> str | None:
    """返回配置中声明的默认远端 Linux 主机名；测试环境中未显式指定配置时不读取开发者私有配置。"""
    if (
        config_path is None
        and os.environ.get("PYTEST_CURRENT_TEST")
        and not os.environ.get("OTTER_VIVADO_REMOTE_CONFIG", "").strip()
    ):
        return None
    cfg, _, _ = _load_optional_config(config_path)
    if not cfg:
        return None
    default_host = str(cfg.get("default_host") or "").strip()
    if default_host and default_host in (cfg.get("hosts") or {}):
        return default_host
    return None


def list_remote_hosts(config_path: Path | str | None = None) -> dict[str, Any]:
    """返回已配置的远程 Linux 主机列表与最近一次探测缓存（纯离线，不发起 SSH）。"""
    cfg, cfg_path, cfg_err = _load_optional_config(config_path)
    example_path = rcore.SOURCE_ROOT / "config" / "remote-hosts.example.json"
    if cfg is None:
        return {
            "configured": False,
            "default_host": "",
            "config_path": str(cfg_path),
            "example_path": str(example_path),
            "error": cfg_err,
            "hosts": [],
        }

    hosts_out: list[dict[str, Any]] = []
    with _PROBE_CACHE_LOCK:
        probe_snapshot = {k: dict(v) for k, v in _PROBE_CACHE.items()}

    for name, prof in sorted(cfg["hosts"].items()):
        tools = prof.get("tools") or {}
        viv_map = tools.get("vivado") or {}
        shared = prof.get("shared") or None
        viv_profiles: list[dict[str, Any]] = []
        for tk in sorted(viv_map.keys()):
            try:
                troot, tver, tenv = rcore.parse_remote_tool_entry(
                    tk, viv_map[tk], tool_name="vivado"
                )
                viv_profiles.append(
                    {
                        "key": tk,
                        "version": tver,
                        "root": troot,
                        "has_env": bool(tenv),
                    }
                )
            except rcore.CliError:
                viv_profiles.append({"key": tk, "version": "", "root": "", "has_env": False})
        entry: dict[str, Any] = {
            "name": name,
            "ssh_alias": prof.get("ssh_alias", ""),
            "work_root": prof.get("work_root", ""),
            "max_jobs": prof.get("max_jobs", 4),
            "max_parallel_builds": prof.get("max_parallel_builds", 1),
            "default_vivado_profile": str(prof.get("default_vivado_profile") or ""),
            "vivado_versions": sorted(viv_map.keys()),
            "vivado_profiles": viv_profiles,
            "has_shared": bool(shared),
            "shared_windows_root": (
                shared.get("windows_root", "") if isinstance(shared, dict) else ""
            ),
            "shared_linux_root": (
                shared.get("linux_root", "") if isinstance(shared, dict) else ""
            ),
            "min_free_gib": prof.get("min_free_gib", 10),
            "warn_free_gib": prof.get("warn_free_gib", 30),
        }
        if name in probe_snapshot:
            entry["last_probe"] = probe_snapshot[name]
        hosts_out.append(entry)

    return {
        "configured": True,
        "default_host": str(cfg.get("default_host") or ""),
        "config_path": str(cfg_path),
        "example_path": str(example_path),
        "error": "",
        "hosts": hosts_out,
    }


def probe_remote_host(
    host: str,
    *,
    vivado_version: str | None = None,
    tool_profile: str | None = None,
    part: str = "",
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    """通过 SSH 探测远端 Linux 主机连通性、Vivado Profile、内存/Swap 与 NVMe 可用磁盘空间。"""
    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)
    profile = rcore.get_profile(cfg, host)
    viv_versions = sorted((profile.get("tools") or {}).get("vivado", {}).keys())
    selected_ver = (
        (tool_profile or "").strip()
        or (vivado_version or "").strip()
        or (viv_versions[-1] if viv_versions else None)
    )

    t0 = time.monotonic()
    try:
        raw = rcore.probe_host(profile, selected_ver)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        disk_kib = int(raw.get("DISK_AVAILABLE_KIB") or 0)
        free_gib = round(disk_kib / 1024.0 / 1024.0, 1) if disk_kib > 0 else None
        work_ok = raw.get("WORK_ROOT_EXISTS") == "yes" and raw.get("WORK_ROOT_WRITABLE") == "yes"
        viv_line = raw.get("VIVADO_VERSION_LINE", "")
        guard = rcore.evaluate_remote_memory_guard(raw, profile, part=part)
        result = {
            "host": host,
            "ssh_alias": profile.get("ssh_alias", ""),
            "ok": bool(work_ok and viv_line != "missing"),
            "work_root": profile.get("work_root", ""),
            "work_root_ready": work_ok,
            "vivado_version": selected_ver or "",
            "tool_profile": raw.get("VIVADO_PROFILE") or selected_ver or "",
            "vivado_version_line": viv_line,
            "disk_free_gib": free_gib,
            "mem_total_gib": guard["mem_total_gib"],
            "mem_available_gib": guard["mem_available_gib"],
            "swap_total_gib": guard["swap_total_gib"],
            "swap_free_gib": guard["swap_free_gib"],
            "recommended_max_jobs": guard["recommended_max_jobs"],
            "memory_warnings": guard["warnings"],
            "hostname": raw.get("HOST", ""),
            "latency_ms": latency_ms,
            "probed_at": time.time(),
            "error": "" if work_ok else f"远端工作目录不可写: {profile.get('work_root', '')}",
        }
    except Exception as exc:
        result = {
            "host": host,
            "ssh_alias": profile.get("ssh_alias", ""),
            "ok": False,
            "work_root": profile.get("work_root", ""),
            "work_root_ready": False,
            "vivado_version": selected_ver or "",
            "tool_profile": selected_ver or "",
            "vivado_version_line": "",
            "disk_free_gib": None,
            "mem_total_gib": None,
            "mem_available_gib": None,
            "swap_total_gib": None,
            "swap_free_gib": None,
            "recommended_max_jobs": None,
            "memory_warnings": [],
            "hostname": "",
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "probed_at": time.time(),
            "error": str(exc),
        }

    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE[host] = dict(result)
    return result


def _resolve_project_dir_and_xpr(project: str | Path) -> tuple[Path, Path | None]:
    p = Path(str(project).strip().strip('"')).expanduser().resolve()
    if p.is_file() and p.suffix.lower() == ".xpr":
        return p.parent, p
    if p.is_dir():
        xprs = sorted(p.glob("*.xpr"))
        return p, (xprs[0] if len(xprs) == 1 else None)
    raise FileNotFoundError(f"工程目录或 .xpr 不存在: {p}")


def _resolve_auto_reference(
    profile: dict[str, Any],
    *,
    host: str,
    workspace: str,
    project_name: str,
    store_path: Path | None = None,
) -> str | None:
    """为 reference='auto' 查找同一主机/工作区/工程最近一次已发布 post_route.dcp 的远端构建句柄。"""
    if not rcore.is_shared_root_available(profile):
        return None
    for item in _load_store(store_path).get("builds") or []:
        if not isinstance(item, dict):
            continue
        if (
            item.get("host") != host
            or item.get("workspace") != workspace
            or item.get("project") != project_name
        ):
            continue
        if str(item.get("state") or "").upper() != "SUCCEEDED":
            continue
        cand_handle = str(item.get("handle") or "").strip()
        if not cand_handle:
            continue
        try:
            parsed = rcore.parse_handle(cand_handle)
            rdir = rcore.shared_result_dir(profile, parsed)
            if (rdir / "artifacts" / "post_route.dcp").is_file() and (
                rdir / "delivery.complete"
            ).is_file():
                return cand_handle
        except Exception:
            continue
    return None


def _map_remote_state_to_console_status(state: str) -> str:
    st = (state or "").strip().upper()
    if st in _ACTIVE_REMOTE_STATES:
        return "running"
    if st == "SUCCEEDED":
        return "completed"
    if st in {"FAILED", "STALE", "PACKAGING_FAILED"}:
        return "failed"
    if st == "CANCELLED":
        return "cancelled"
    return "unknown"


def _parse_iso_epoch(raw: str | None) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


def _extract_remote_phase(last_marker: str, tail_lines: list[str], state: str) -> str:
    for line in reversed(tail_lines):
        m = _RE_PHASE_LINE.search(line)
        if m:
            return m.group(0).strip()[:160]
    if last_marker:
        m = _RE_MARKER_STAGE.match(last_marker.strip())
        if m:
            stage = m.group(1)
            detail = (m.group(2) or "").strip()
            return f"{stage}: {detail}" if detail else stage
        return last_marker.strip()[:160]
    return {
        "QUEUED": "Linux 主机队列等待中",
        "STARTING": "正在准备远端构建环境",
        "RUNNING": "Linux Vivado 编译中",
        "PACKAGING": "正在打包回传产物",
        "SUCCEEDED": "远端构建完成",
        "FAILED": "远端构建失败",
        "STALE": "远端进程异常中断",
        "PACKAGING_FAILED": "远端产物打包失败",
        "CANCELLED": "远端构建已取消",
    }.get((state or "").upper(), state or "未知")


def record_cli_remote_submission(
    submission: rcore.BuildSubmission,
    *,
    goal: str = "",
    store_path: Path | None = None,
) -> dict[str, Any]:
    """将 CLI / MCP 提交的远程构建登记到本地跟踪表，让 18765 控制台立即可见。"""
    now = time.time()
    handle = submission.handle
    info = submission.info
    probe = submission.probe if isinstance(submission.probe, dict) else {}
    tool_profile = (
        str(probe.get("VIVADO_PROFILE") or getattr(info, "tool_profile", "") or "").strip()
    )
    mem_warn_raw = str(probe.get("MEMORY_WARNINGS") or "").strip()
    mem_warnings = (
        [w.strip() for w in mem_warn_raw.split(" | ") if w.strip()] if mem_warn_raw else []
    )
    rec = {
        "handle": str(handle),
        "host": handle.host,
        "workspace": handle.workspace,
        "project": info.name,
        "project_path": str(info.root),
        "xpr_path": str(info.xpr) if getattr(info, "xpr", None) else "",
        "top": getattr(info, "top", "") or "",
        "part": getattr(info, "part", "") or "",
        "vivado_version": info.vivado_version,
        "tool_profile": tool_profile or info.vivado_version,
        "target": submission.options.target,
        "reference": submission.options.reference_handle or "",
        "jobs": submission.jobs,
        "goal": goal or f"Linux({handle.host}) {submission.options.target}",
        "client": detect_client_source(),
        "state": "QUEUED",
        "last_marker": "",
        "submitted_at": now,
        "started_at": now,
        "finished_at": None,
        "updated_at": now,
        "runner_pid": None,
        "exit_code": None,
        "build_result": "",
        "fetched_dir": "",
        "timing": {},
        "utilization": {},
        "artifacts": [],
        "log_tail": [],
        "memory_warnings": mem_warnings,
        "last_error": "",
    }
    return _upsert_store_record(rec, store_path=store_path)


def submit_remote_xpr_build(
    host: str,
    project: str | Path,
    *,
    workspace: str | None = None,
    target: str = "bitstream",
    reference: str | None = None,
    jobs: int | None = None,
    vivado_version: str | None = None,
    tool_profile: str | None = None,
    generics: dict[str, Any] | list[str] | tuple[str, ...] | None = None,
    verilog_defines: dict[str, Any] | list[str] | tuple[str, ...] | None = None,
    artifact_suffix: str = "",
    goal: str = "",
    skip_preflight: bool = False,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """本地秒级预检后提交工程到远端 Linux Vivado 主机，并登记到控制台跟踪表。"""
    eff_target = (target or "bitstream").strip().lower()
    if eff_target in {"impl", "route_design"}:
        eff_target = "route"
    elif eff_target in {"bit", "write_bitstream"}:
        eff_target = "bitstream"

    project_dir, xpr_path = _resolve_project_dir_and_xpr(project)
    preflight_res: dict[str, Any] | None = None
    if not skip_preflight and xpr_path is not None:
        start_hint = "synth" if eff_target == "synth" else "auto"
        preflight_res = run_preflight(xpr_path, start=start_hint)
        if preflight_res.get("errors"):
            return blocked_payload(preflight_res)

    eff_workspace = (
        (workspace or "").strip()
        or os.environ.get("CODEX_THREAD_ID", "").strip()
        or f"otter-{project_dir.name}"
    )
    eff_workspace = re.sub(r"[^A-Za-z0-9._-]+", "-", eff_workspace).strip("-.") or "otter"

    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)
    profile = rcore.get_profile(cfg, host)

    eff_ref = reference
    auto_ref_note = ""
    if isinstance(reference, str) and reference.strip().lower() == "auto":
        if eff_target != "synth":
            proj_name = xpr_path.stem if xpr_path is not None else project_dir.name
            resolved_ref = _resolve_auto_reference(
                profile,
                host=host,
                workspace=eff_workspace,
                project_name=proj_name,
                store_path=store_path,
            )
            if resolved_ref:
                eff_ref = resolved_ref
                auto_ref_note = resolved_ref
            else:
                eff_ref = None
        else:
            eff_ref = None
    elif isinstance(reference, str) and reference.strip().lower() in {"", "none", "off"}:
        eff_ref = None

    with rcore.workspace_lease(profile, eff_workspace, initialize=True):
        submission = rcore.submit_remote_build(
            cfg,
            host=host,
            project=project_dir,
            vivado_version=vivado_version,
            jobs=jobs,
            target=eff_target,
            reference=eff_ref,
            workspace=eff_workspace,
            tool_profile=tool_profile,
            generics=generics,
            verilog_defines=verilog_defines,
            artifact_suffix=artifact_suffix,
        )
    rec = record_cli_remote_submission(
        submission,
        goal=goal or f"Linux({host}) {eff_target}" + (" [增量]" if eff_ref else ""),
        store_path=store_path,
    )
    out: dict[str, Any] = {
        "ok": True,
        "execution_host": host,
        "handle": rec["handle"],
        "host": host,
        "workspace": rec["workspace"],
        "project": rec["project"],
        "vivado_version": rec["vivado_version"],
        "tool_profile": rec["tool_profile"],
        "target": eff_target,
        "jobs": submission.jobs,
        "state": rec["state"],
        "still_running": True,
        "incremental_reference": auto_ref_note or rec["reference"],
        "watch_cmd": f'"{sys.executable}" -B -m vivado_mcp watch --remote {rec["handle"]}',
    }
    if isinstance(submission.probe, dict) and submission.probe.get("TRANSFER_MODE"):
        out["transfer_mode"] = submission.probe["TRANSFER_MODE"]
    if rec.get("memory_warnings"):
        out["memory_warnings"] = rec["memory_warnings"]
    pf_brief = warnings_brief(preflight_res) if preflight_res else None
    if pf_brief:
        out["preflight"] = pf_brief
    return out


def submit_remote_tcl_build(
    host: str,
    *,
    manifest: str | Path | None = None,
    tcl_file: str | Path | None = None,
    name: str = "",
    vivado_version: str | None = None,
    tool_profile: str | None = None,
    inputs: list[str] | tuple[str, ...] | None = None,
    arguments: list[str] | tuple[str, ...] | None = None,
    part: str = "",
    root_dir: str | Path | None = None,
    workspace: str | None = None,
    jobs: int | None = None,
    goal: str = "",
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """提交远端原生 Tcl 作业（支持 manifest 清单或直传 tcl_file）并同步至 18765 控制台。"""
    if not manifest and not tcl_file:
        raise ValueError("action=run_tcl 需要 options.manifest（job.json）或 options.tcl_file")
    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)

    default_ws_stem = ""
    if manifest:
        default_ws_stem = Path(str(manifest)).stem
    elif tcl_file:
        default_ws_stem = Path(str(tcl_file)).stem
    eff_workspace = (
        (workspace or "").strip()
        or os.environ.get("CODEX_THREAD_ID", "").strip()
        or f"otter-tcl-{default_ws_stem or 'job'}"
    )
    eff_workspace = re.sub(r"[^A-Za-z0-9._-]+", "-", eff_workspace).strip("-.") or "otter-tcl"

    profile = rcore.get_profile(cfg, host)
    with rcore.workspace_lease(profile, eff_workspace, initialize=True):
        submission = rcore.submit_remote_tcl_job(
            cfg,
            host=host,
            workspace=eff_workspace,
            manifest=Path(manifest) if manifest else None,
            tcl_file=Path(tcl_file) if tcl_file else None,
            name=name,
            vivado_version=vivado_version,
            tool_profile=tool_profile,
            inputs=list(inputs or ()),
            arguments=[str(a) for a in (arguments or ())],
            part=part,
            root_dir=Path(root_dir) if root_dir else None,
            jobs=jobs,
        )
    rec = record_cli_remote_submission(
        submission,
        goal=goal or f"Linux Tcl({host}) {submission.info.name}",
        store_path=store_path,
    )
    out: dict[str, Any] = {
        "ok": True,
        "execution_host": host,
        "handle": rec["handle"],
        "host": host,
        "workspace": rec["workspace"],
        "project": rec["project"],
        "vivado_version": rec["vivado_version"],
        "tool_profile": rec["tool_profile"],
        "target": "script",
        "jobs": submission.jobs,
        "state": rec["state"],
        "still_running": True,
        "watch_cmd": f'"{sys.executable}" -B -m vivado_mcp watch --remote {rec["handle"]}',
    }
    if isinstance(submission.probe, dict) and submission.probe.get("TRANSFER_MODE"):
        out["transfer_mode"] = submission.probe["TRANSFER_MODE"]
    if rec.get("memory_warnings"):
        out["memory_warnings"] = rec["memory_warnings"]
    return out


_OOC_INCLUDE_EXTS = frozenset(
    {
        ".sv",
        ".v",
        ".svh",
        ".vh",
        ".h",
        ".vhd",
        ".vhdl",
        ".inc",
        ".mem",
        ".hex",
        ".coe",
        ".mif",
        ".dat",
        ".txt",
        ".xci",
        ".xdc",
    }
)
_OOC_SKIP_DIRS = frozenset(
    {
        ".git",
        ".runs",
        ".sim",
        ".work",
        ".cache",
        ".Xil",
        "Debug",
        "Download",
        "99_垃圾堆",
        "__pycache__",
        "node_modules",
    }
)


def _select_remote_ooc_profile(
    profile: dict[str, Any], *, requested_profile: str | None, part: str
) -> str:
    """为远端 OOC 综合选择匹配的 Vivado Profile（显式 > FMSH 器件匹配 > 默认 Profile > 最高版本）。"""
    viv_map = (profile.get("tools") or {}).get("vivado") or {}
    if not viv_map:
        raise rcore.CliError("远端主机未配置任何 Vivado 工具路径")
    req = (requested_profile or "").strip()
    if req:
        if req not in viv_map:
            avail = ", ".join(sorted(viv_map))
            raise rcore.CliError(
                f"远端主机未配置 Vivado profile {req!r}（可用: {avail}）"
            )
        return req
    p_low = (part or "").strip().lower()
    if p_low.startswith("fm"):
        if any(tok in p_low for tok in ("325", "410", "690")):
            for cand in ("2022.1-325t", "2018.3-325t"):
                if cand in viv_map:
                    return cand
        if "50t" in p_low:
            for cand in ("2022.1-50t", "2018.3-50t"):
                if cand in viv_map:
                    return cand
        for cand in ("2022.1", "2018.3"):
            if cand in viv_map:
                return cand
        raise rcore.CliError(
            f"器件 {part} 属于国产/复微系列，但远端未匹配到对应 profile；请显式指定 profile 或改用 host='local'"
        )
    default_key = str(profile.get("default_vivado_profile") or "").strip()
    if default_key and default_key in viv_map:
        return default_key
    return sorted(viv_map.keys())[-1]


def submit_remote_ooc_synth(
    host: str,
    *,
    top: str,
    part: str,
    files: list[str],
    include_dirs: list[str] | None = None,
    defines: dict[str, Any] | list[str] | None = None,
    generics: dict[str, Any] | list[str] | None = None,
    clock_port: str | None = None,
    clock_period_ns: float | None = None,
    synth_args: list[str] | None = None,
    profile: str | None = None,
    workspace: str | None = None,
    jobs: int | None = None,
    goal: str = "",
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """将独立 Out-of-Context 综合打包为自包含相对路径原生 Tcl 作业并提交至远端 Linux 主机。"""
    from vivado_mcp.batch_jobs import (
        _RE_CLOCK_PORT,
        _RE_SYNTH_ARG_TOKEN,
        _normalize_kv_items,
    )
    from vivado_mcp.vivado.tcl_utils import tcl_quote, validate_identifier

    validate_identifier(top, "top")
    validate_identifier(part, "part")
    if not isinstance(files, list) or not files:
        raise ValueError("files 必须是非空源文件路径列表")

    resolved_files: list[Path] = []
    for raw_file in files:
        if not isinstance(raw_file, str) or not raw_file.strip():
            raise ValueError("files 中的路径不能为空")
        fpath = Path(raw_file.strip()).expanduser().resolve()
        if not fpath.is_file():
            raise FileNotFoundError(f"设计文件不存在: {fpath}")
        if not str(fpath).isascii():
            raise ValueError(f"检测到非 ASCII 源文件路径，已停止生成远端 OOC 综合脚本：{fpath}")
        ext = fpath.suffix.lower()
        if ext not in {".sv", ".v", ".vhd", ".vhdl", ".xci", ".xdc"}:
            raise ValueError(
                f"不支持的文件类型: {ext or '(无扩展名)'} ({fpath})；"
                "支持 .sv/.v/.vhd/.vhdl/.xci/.xdc"
            )
        resolved_files.append(fpath)

    resolved_inc_dirs: list[Path] = []
    for raw_inc in include_dirs or []:
        if not isinstance(raw_inc, str) or not raw_inc.strip():
            raise ValueError("include_dirs 中的路径不能为空")
        ipath = Path(raw_inc.strip()).expanduser().resolve()
        if not ipath.is_dir():
            raise FileNotFoundError(f"include 目录不存在: {ipath}")
        if not str(ipath).isascii():
            raise ValueError(f"检测到非 ASCII include 目录，已停止生成远端 OOC 综合脚本：{ipath}")
        resolved_inc_dirs.append(ipath)

    define_items = _normalize_kv_items(defines, kind="defines", allow_empty_val=True)
    generic_items = _normalize_kv_items(generics, kind="generics", allow_empty_val=False)

    if (clock_port is None) != (clock_period_ns is None):
        raise ValueError("clock_port 和 clock_period_ns 必须同时提供")
    xdc_text: str | None = None
    if clock_port is not None and clock_period_ns is not None:
        port_clean = str(clock_port).strip()
        if not port_clean or not _RE_CLOCK_PORT.fullmatch(port_clean):
            raise ValueError(f"clock_port 含非法字符: {clock_port!r}")
        period = float(clock_period_ns)
        if not math.isfinite(period) or period <= 0:
            raise ValueError(f"clock_period_ns 必须是大于 0 的有限数字，收到 {clock_period_ns!r}")
        xdc_text = f"create_clock -name ooc_clk -period {period:g} [get_ports {{{port_clean}}}]\n"

    extra_tokens: list[str] = []
    for tok in synth_args or []:
        if not isinstance(tok, str) or not tok.strip():
            raise ValueError("synth_args 参数不能为空")
        clean_tok = tok.strip()
        if not _RE_SYNTH_ARG_TOKEN.fullmatch(clean_tok):
            raise ValueError(f"synth_args 含非法字符: {tok!r}")
        extra_tokens.append(clean_tok)

    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)
    host_profile = rcore.get_profile(cfg, host)
    selected_profile = _select_remote_ooc_profile(
        host_profile, requested_profile=profile, part=part
    )
    _, selected_ver, _ = rcore.resolve_remote_tool(
        host_profile, selected_profile, tool_name="vivado"
    )

    all_paths = [*resolved_files, *resolved_inc_dirs]
    try:
        common = Path(os.path.commonpath([str(p) for p in all_paths]))
        common_root: Path | None = common if common.is_dir() else common.parent
    except ValueError:
        common_root = None

    with tempfile.TemporaryDirectory(prefix="otter-remote-ooc-") as tmp_name:
        stage = Path(tmp_name)
        src_root = stage / "src"
        src_root.mkdir(parents=True, exist_ok=True)
        staged_inputs: list[Path] = []
        rel_file_map: list[tuple[Path, str]] = []

        def _stage_rel_for(p: Path, fallback_idx: int) -> Path:
            if common_root is not None:
                return Path("src") / p.relative_to(common_root)
            return Path("src") / f"g{fallback_idx}" / p.name

        for idx, fpath in enumerate(resolved_files):
            rel_p = _stage_rel_for(fpath, idx)
            dst = stage / rel_p
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fpath, dst)
            staged_inputs.append(dst)
            rel_file_map.append((fpath, rel_p.as_posix()))

        staged_inc_rels: list[str] = []
        for idx, idir in enumerate(resolved_inc_dirs):
            inc_rel = (
                Path("src") / idir.relative_to(common_root)
                if common_root is not None
                else Path("src") / f"inc{idx}"
            )
            dst_dir = stage / inc_rel
            dst_dir.mkdir(parents=True, exist_ok=True)
            staged_inc_rels.append(inc_rel.as_posix())
            for cur_root, dirnames, filenames in os.walk(idir):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in _OOC_SKIP_DIRS and not d.endswith((".runs", ".sim", ".gen"))
                ]
                cur_p = Path(cur_root)
                for fname in filenames:
                    src_f = cur_p / fname
                    if src_f.suffix.lower() not in _OOC_INCLUDE_EXTS:
                        continue
                    rel_inside = src_f.relative_to(idir)
                    dst_f = dst_dir / rel_inside
                    if not dst_f.exists():
                        dst_f.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_f, dst_f)
                        staged_inputs.append(dst_f)

        read_lines: list[str] = []
        for fpath, rel_posix in rel_file_map:
            ext = fpath.suffix.lower()
            expr = f'[file join $work_dir "{rel_posix}"]'
            if ext == ".sv":
                read_lines.append(f"read_verilog -sv {expr}")
            elif ext == ".v":
                read_lines.append(f"read_verilog {expr}")
            elif ext in {".vhd", ".vhdl"}:
                read_lines.append(f"read_vhdl {expr}")
            elif ext == ".xci":
                read_lines.append(f"read_ip {expr}")
            elif ext == ".xdc":
                read_lines.append(f"read_xdc {expr}")

        if xdc_text is not None:
            xdc_file = stage / "ooc_clock.xdc"
            xdc_file.write_text(xdc_text, encoding="utf-8", newline="\n")
            staged_inputs.append(xdc_file)
            read_lines.append('read_xdc [file join $work_dir "ooc_clock.xdc"]')

        synth_parts = [
            "synth_design",
            f"-top {top}",
            f"-part {part}",
            "-mode out_of_context",
        ]
        if staged_inc_rels:
            for r in staged_inc_rels:
                read_lines.insert(0, f'file mkdir [file join $work_dir "{r}"]')
            inc_exprs = " ".join(f'[file join $work_dir "{r}"]' for r in staged_inc_rels)
            synth_parts.append(f"-include_dirs [list {inc_exprs}]")
        for item in define_items:
            synth_parts.append(f"-verilog_define {tcl_quote(item)}")
        for item in generic_items:
            synth_parts.append(f"-generic {tcl_quote(item)}")
        synth_parts.extend(extra_tokens)

        tcl_lines = [
            "# Generated by otter-vivado run_ooc_synth (remote Linux)",
            f"# Top: {top} | Part: {part}",
            "set work_dir $::env(FPGA_REMOTE_WORK_DIR)",
            "set art_dir  $::env(FPGA_REMOTE_ARTIFACT_DIR)",
            'if {[info exists ::env(FPGA_REMOTE_JOBS)] && [string is integer -strict $::env(FPGA_REMOTE_JOBS)] && $::env(FPGA_REMOTE_JOBS) >= 1} {',
            "    set _jobs [expr {$::env(FPGA_REMOTE_JOBS) > 8 ? 8 : $::env(FPGA_REMOTE_JOBS)}]",
            "    catch {set_param general.maxThreads $_jobs}",
            "}",
            *read_lines,
            " ".join(synth_parts),
            'report_timing_summary -file [file join $art_dir "timing_summary.rpt"]',
            'report_utilization -file [file join $art_dir "utilization.rpt"]',
            'report_utilization -hierarchical -hierarchical_depth 4 -file [file join $art_dir "utilization_hier.rpt"]',
            'puts "REMOTE_BUILD_OOC_DONE=1"',
            "",
        ]
        tcl_file = stage / "ooc_synth.tcl"
        tcl_file.write_text("\n".join(tcl_lines), encoding="utf-8", newline="\n")

        eff_ws = (workspace or "").strip() or f"ooc-{top}"
        res = submit_remote_tcl_build(
            host,
            tcl_file=tcl_file,
            name=f"ooc-{top}",
            vivado_version=selected_ver or None,
            tool_profile=selected_profile,
            inputs=staged_inputs,
            part=part,
            root_dir=stage,
            workspace=eff_ws,
            jobs=jobs,
            goal=goal or f"Linux OOC({host}) {top} [{part}]",
            config_path=cfg_file,
            store_path=store_path,
        )
    # 补充 top/part 信息回写本地跟踪表，便于控制台展示
    with contextlib.suppress(Exception):
        existing = _get_store_record(res["handle"], store_path=store_path)
        if existing:
            existing["top"] = top
            existing["part"] = part
            _upsert_store_record(existing, store_path=store_path)
    res["top"] = top
    res["part"] = part
    res["target"] = "ooc_synth"
    return res


def wait_remote_ooc_synth(
    handle: str,
    *,
    wait_seconds: int = 45,
    output_dir: str | Path | None = None,
    top: str = "",
    part: str = "",
    host: str = "",
    watch_cmd: str = "",
    poll_interval: float = 2.5,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """在单次 MCP 等待窗内轮询远端 OOC 综合；若按时完成则自动拉回并解析时序与资源摘要。"""
    deadline = time.monotonic() + max(1, int(wait_seconds))
    snap: dict[str, Any] = {}
    while True:
        snap = refresh_remote_build(
            handle,
            include_logs=True,
            tail_lines=20,
            config_path=config_path,
            store_path=store_path,
        )
        state = str(snap.get("state") or "UNKNOWN").upper()
        if state == "SUCCEEDED":
            fetched = fetch_remote_artifacts(
                handle,
                output_dir=output_dir,
                extract=True,
                config_path=config_path,
                store_path=store_path,
            )
            return {
                "ok": True,
                "status": "completed",
                "execution_host": host or snap.get("host", ""),
                "handle": handle,
                "top": top,
                "part": part,
                "state": state,
                "elapsed_sec": snap.get("elapsed_sec"),
                "exit_code": snap.get("exit_code", 0),
                "timing": fetched.get("timing") or {},
                "utilization": fetched.get("utilization") or {},
                "fetched_dir": fetched.get("fetched_dir", ""),
                "artifacts_dir": fetched.get("artifacts_dir", ""),
                "artifacts": fetched.get("artifacts") or [],
            }
        if state in {"FAILED", "STALE", "PACKAGING_FAILED", "CANCELLED"}:
            return {
                "ok": False,
                "status": "failed" if state != "CANCELLED" else "cancelled",
                "execution_host": host or snap.get("host", ""),
                "handle": handle,
                "top": top,
                "part": part,
                "state": state,
                "elapsed_sec": snap.get("elapsed_sec"),
                "exit_code": snap.get("exit_code"),
                "current_phase": snap.get("current_phase", ""),
                "log_tail": snap.get("log_tail") or [],
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))

    return {
        "ok": True,
        "status": "running",
        "still_running": True,
        "execution_host": host or snap.get("host", ""),
        "handle": handle,
        "top": top,
        "part": part,
        "state": snap.get("state", "RUNNING"),
        "current_phase": snap.get("current_phase", ""),
        "elapsed_sec": snap.get("elapsed_sec"),
        "watch_cmd": watch_cmd or f'"{sys.executable}" -B -m vivado_mcp watch --remote {handle}',
    }


def read_remote_build_logs(
    handle: str,
    *,
    tail_lines: int = 80,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    """通过 SSH 读取远端构建日志尾部（优先合并 vivado-driver.log 与活跃 runme.log）。"""
    parsed = rcore.parse_handle(handle)
    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)
    profile = rcore.get_profile(cfg, parsed.host)
    root = rcore.remote_build_root(profile, parsed)
    limit = max(10, min(int(tail_lines), 400))
    script = f"""set -eu
root={shlex.quote(root)}
driver="$root/logs/vivado-driver.log"
runme=$(ls -t "$root"/work/*.runs/*/runme.log 2>/dev/null | head -n 1 || true)
if [ -n "$runme" ] && [ -f "$runme" ]; then
    printf '=== %s ===\\n' "$(basename "$(dirname "$runme")")/runme.log"
    tail -n {limit} "$runme" || true
elif [ -f "$driver" ]; then
    tail -n {limit} "$driver" || true
else
    printf '(日志尚未生成)\\n'
fi
"""
    raw = rcore.ssh_bash(profile, script)
    lines = [ln.rstrip("\r") for ln in raw.splitlines()]
    return {
        "handle": str(parsed),
        "host": parsed.host,
        "tail_lines": len(lines),
        "lines": lines,
        "text": "\n".join(lines),
    }


def refresh_remote_build(
    handle: str,
    *,
    include_logs: bool = True,
    tail_lines: int = 30,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """查询单个远端构建的最新状态与尾部日志，并同步回本地跟踪表。"""
    parsed = rcore.parse_handle(handle)
    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)
    profile = rcore.get_profile(cfg, parsed.host)
    status_map = rcore.get_build_status(profile, parsed, include_size=False)

    tail: list[str] = []
    if include_logs:
        with contextlib.suppress(Exception):
            log_res = read_remote_build_logs(
                str(parsed), tail_lines=tail_lines, config_path=cfg_file
            )
            tail = log_res.get("lines") or []

    existing = _get_store_record(str(parsed), store_path=store_path) or {}
    now = time.time()
    state = status_map.get("STATE", existing.get("state") or "UNKNOWN")
    started = _parse_iso_epoch(status_map.get("STARTED_AT")) or existing.get("started_at") or now
    finished = _parse_iso_epoch(status_map.get("FINISHED_AT")) or existing.get("finished_at")
    if state not in _ACTIVE_REMOTE_STATES and finished is None:
        finished = now
    last_marker = status_map.get("LAST_MARKER", existing.get("last_marker", ""))
    runner_pid_raw = status_map.get("RUNNER_PID", "")
    exit_raw = status_map.get("EXIT_CODE", "")

    rec = {
        "handle": str(parsed),
        "host": parsed.host,
        "workspace": parsed.workspace,
        "project": existing.get("project") or parsed.project,
        "project_path": existing.get("project_path", ""),
        "xpr_path": existing.get("xpr_path", ""),
        "top": existing.get("top", ""),
        "part": existing.get("part", ""),
        "vivado_version": existing.get("vivado_version", ""),
        "target": existing.get("target", "bitstream"),
        "reference": existing.get("reference", ""),
        "jobs": existing.get("jobs"),
        "goal": existing.get("goal") or f"Linux({parsed.host}) {parsed.project}",
        "client": existing.get("client") or detect_client_source(),
        "state": state,
        "last_marker": last_marker,
        "current_phase": _extract_remote_phase(last_marker, tail, state),
        "submitted_at": existing.get("submitted_at") or started,
        "started_at": started,
        "finished_at": finished,
        "updated_at": now,
        "last_polled_at": now,
        "runner_pid": (
            int(runner_pid_raw) if runner_pid_raw.isdigit() else existing.get("runner_pid")
        ),
        "exit_code": (
            int(exit_raw) if exit_raw.lstrip("-").isdigit() else existing.get("exit_code")
        ),
        "build_result": status_map.get("BUILD_RESULT", existing.get("build_result", "")),
        "log_tail": [{"line": idx + 1, "text": ln} for idx, ln in enumerate(tail[-tail_lines:])],
        "last_error": "",
        "poll_failures": 0,
    }
    saved = _upsert_store_record(rec, store_path=store_path)
    return {
        "handle": saved["handle"],
        "host": saved["host"],
        "project": saved["project"],
        "state": saved["state"],
        "status": _map_remote_state_to_console_status(saved["state"]),
        "current_phase": saved["current_phase"],
        "last_marker": saved["last_marker"],
        "exit_code": saved["exit_code"],
        "build_result": saved["build_result"],
        "fetched_dir": saved.get("fetched_dir", ""),
        "elapsed_sec": round(
            max(0.0, (saved["finished_at"] or now) - float(saved["started_at"] or now)), 1
        ),
        "log_tail": tail[-12:],
    }


def sync_host_remote_builds(
    host: str,
    *,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """从远端 Linux 主机同步历史/运行中的构建列表到本地跟踪表。"""
    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)
    profile = rcore.get_profile(cfg, host)
    records = rcore.get_remote_build_records(profile, host)
    synced: list[str] = []
    now = time.time()
    for br in records[:20]:
        existing = _get_store_record(str(br.handle), store_path=store_path) or {}
        rec = {
            "handle": str(br.handle),
            "host": br.handle.host,
            "workspace": br.handle.workspace,
            "project": existing.get("project") or br.handle.project,
            "state": br.state,
            "current_phase": existing.get("current_phase")
            or _extract_remote_phase(existing.get("last_marker", ""), [], br.state),
            "submitted_at": existing.get("submitted_at") or now,
            "started_at": existing.get("started_at") or now,
            "finished_at": existing.get("finished_at")
            or (None if br.state in _ACTIVE_REMOTE_STATES else now),
            "updated_at": now,
            "last_polled_at": now,
            "goal": existing.get("goal") or f"Linux({host}) {br.handle.project}",
            "client": existing.get("client") or "Remote",
        }
        _upsert_store_record(rec, store_path=store_path)
        synced.append(str(br.handle))
    return {"host": host, "synced": len(synced), "handles": synced}


def fetch_remote_artifacts(
    handle: str,
    *,
    output_dir: str | Path | None = None,
    extract: bool = True,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """拉回远端构建产物（.bit/.ltx/.xsa/.rpt），自动解析时序与资源摘要并写回跟踪表。"""
    parsed = rcore.parse_handle(handle)
    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)
    profile = rcore.get_profile(cfg, parsed.host)

    if output_dir and str(output_dir).strip():
        out_path = Path(str(output_dir).strip()).expanduser().resolve()
    else:
        out_path = user_cache_root() / "remote_results" / parsed.host
    with rcore.workspace_lease(profile, parsed.workspace, initialize=False):
        result = rcore.fetch_remote_build(
            profile, parsed, output=out_path, extract=bool(extract)
        )
    fetched_root = result.extract_dir or (result.package.parent if result.package else out_path)

    timing: dict[str, Any] = {}
    utilization: dict[str, Any] = {}
    artifacts: list[dict[str, Any]] = []
    artifacts_root: Path | None = None
    if fetched_root and fetched_root.is_dir():
        art_dir = fetched_root / "artifacts"
        scan_dir = art_dir if art_dir.is_dir() else fetched_root
        artifacts_root = scan_dir
        with contextlib.suppress(Exception):
            from vivado_mcp.batch_jobs import parse_directory_reports

            parsed_dir = parse_directory_reports(scan_dir, is_failed=False)
            p_timing = parsed_dir.get("timing")
            if isinstance(p_timing, dict) and p_timing.get("wns") is not None:
                timing = p_timing
            if isinstance(parsed_dir.get("utilization"), dict) and any(
                parsed_dir["utilization"].values()
            ):
                utilization = parsed_dir["utilization"]
        with contextlib.suppress(Exception):
            summary_data = rcore.summarize_artifacts(fetched_root, require_success=False)
            t_raw = summary_data.get("timing") or {}
            if not timing and isinstance(t_raw, dict) and t_raw.get("wns_ns") is not None:
                wns_val = float(t_raw["wns_ns"])
                timing = {
                    "wns": wns_val,
                    "tns": t_raw.get("tns_ns"),
                    "whs": t_raw.get("whs_ns"),
                    "ths": t_raw.get("ths_ns"),
                    "met": bool(t_raw.get("constraints_met", wns_val >= 0.0)),
                    "stage": summary_data.get("timing_stage", "post-route"),
                    "parse_status": "ok",
                }
            if not utilization:
                u_scope = (summary_data.get("utilization") or {}).get("scope") or {}
                u_metrics = u_scope.get("metrics") or {}
                if isinstance(u_metrics, dict) and u_metrics:
                    utilization = {
                        "lut": {
                            "used": u_metrics.get("total_luts"),
                            "available": None,
                            "pct": None,
                        },
                        "ff": {"used": u_metrics.get("ffs"), "available": None, "pct": None},
                        "dsp": {"used": u_metrics.get("dsp"), "available": None, "pct": None},
                        "uram": {"used": u_metrics.get("uram"), "available": None, "pct": None},
                    }
        seen_rel: set[str] = set()
        for ext in ("*.bit", "*.ltx", "*.xsa", "*.rpt", "*.dcp"):
            for fp in sorted(scan_dir.rglob(ext)):
                if fp.is_file():
                    with contextlib.suppress(OSError, ValueError):
                        rel = fp.relative_to(scan_dir).as_posix()
                        if rel in seen_rel:
                            continue
                        seen_rel.add(rel)
                        artifacts.append(
                            {
                                "name": fp.name,
                                "rel": rel,
                                "path": str(fp),
                                "size": fp.stat().st_size,
                                "kind": fp.suffix.lstrip(".").lower(),
                            }
                        )

    existing = _get_store_record(str(parsed), store_path=store_path) or {}
    now = time.time()
    rec = {
        "handle": str(parsed),
        "host": parsed.host,
        "workspace": parsed.workspace,
        "project": existing.get("project") or parsed.project,
        "state": existing.get("state") or "SUCCEEDED",
        "fetched_dir": str(fetched_root) if fetched_root else "",
        "artifacts_dir": str(artifacts_root) if artifacts_root else "",
        "fetched_at": now,
        "updated_at": now,
        "timing": timing or existing.get("timing") or {},
        "utilization": utilization or existing.get("utilization") or {},
        "artifacts": artifacts[:40],
    }
    _upsert_store_record(rec, store_path=store_path)
    return {
        "ok": True,
        "handle": str(parsed),
        "host": parsed.host,
        "fetched_dir": rec["fetched_dir"],
        "artifacts_dir": rec["artifacts_dir"],
        "package": str(result.package) if result.package else "",
        "timing": rec["timing"],
        "utilization": rec["utilization"],
        "artifact_count": len(artifacts),
        "artifacts": [a["rel"] for a in artifacts[:24]],
    }


def cancel_remote_build_job(
    handle: str,
    *,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """取消活跃远端 Vivado 构建并将本地跟踪表更新为 CANCELLED。"""
    parsed = rcore.parse_handle(handle)
    cfg_file = Path(config_path).expanduser() if config_path else default_remote_config_path()
    cfg = rcore.load_config(cfg_file)
    profile = rcore.get_profile(cfg, parsed.host)
    with rcore.workspace_lease(profile, parsed.workspace, initialize=False):
        cancel_map = rcore.cancel_remote_build(profile, parsed)
    existing = _get_store_record(str(parsed), store_path=store_path) or {}
    now = time.time()
    state = cancel_map.get("STATE", "CANCELLED")
    rec = {
        **existing,
        "handle": str(parsed),
        "host": parsed.host,
        "workspace": parsed.workspace,
        "project": existing.get("project") or parsed.project,
        "state": state,
        "current_phase": _extract_remote_phase("", [], state),
        "finished_at": existing.get("finished_at") or now,
        "updated_at": now,
    }
    saved = _upsert_store_record(rec, store_path=store_path)
    return {
        "ok": True,
        "handle": saved["handle"],
        "host": saved["host"],
        "state": saved["state"],
        "status": _map_remote_state_to_console_status(saved["state"]),
        "already_terminal": cancel_map.get("ALREADY_TERMINAL") == "1",
        "killed": cancel_map.get("KILLED") == "1",
        "current_phase": saved["current_phase"],
    }


def list_tracked_remote_builds(
    *,
    host: str | None = None,
    limit: int = 20,
    store_path: Path | None = None,
) -> list[dict[str, Any]]:
    builds = _load_store(store_path).get("builds") or []
    out: list[dict[str, Any]] = []
    for item in builds:
        if not isinstance(item, dict):
            continue
        if host and item.get("host") != host:
            continue
        out.append(dict(item))
        if len(out) >= limit:
            break
    return out


def to_console_remote_job(record: dict[str, Any]) -> dict[str, Any]:
    """将远端 Linux 构建记录转换为 18765 控制台原生 batch_job 兼容卡片结构。"""
    now = time.time()
    state = str(record.get("state") or "UNKNOWN").upper()
    status = _map_remote_state_to_console_status(state)
    started = float(record.get("started_at") or record.get("submitted_at") or now)
    finished = record.get("finished_at")
    elapsed = round(
        max(0.0, (float(finished) if finished else now) - started),
        1,
    )
    host = str(record.get("host") or "linux")
    handle = str(record.get("handle") or "")
    fetched_dir = str(record.get("fetched_dir") or "")
    reports = [
        a
        for a in (record.get("artifacts") or [])
        if isinstance(a, dict) and str(a.get("kind") or "") in {"rpt", "log", "txt"}
    ]
    timing = record.get("timing") if isinstance(record.get("timing"), dict) else {}
    if not timing:
        timing = {
            "wns": None,
            "tns": None,
            "whs": None,
            "ths": None,
            "met": None,
            "stage": "unknown",
            "parse_status": "missing",
        }
    return {
        "job_id": f"remote:{handle}",
        "kind": "remote_linux",
        "is_remote_host": True,
        "remote_host": host,
        "remote_handle": handle,
        "remote_state": state,
        "remote_target": str(record.get("target") or "bitstream"),
        "remote_reference": str(record.get("reference") or ""),
        "fetched_dir": fetched_dir,
        "can_fetch": status in {"completed", "failed"},
        "status": status,
        "started_at": started,
        "finished_at": float(finished) if finished else None,
        "elapsed_sec": elapsed,
        "exit_code": record.get("exit_code"),
        "pid": record.get("runner_pid"),
        "owner_pid": 0,
        "is_local_owner": True,
        "client": str(record.get("client") or "Antigravity"),
        "goal": str(record.get("goal") or f"Linux({host}) {record.get('target') or 'bitstream'}"),
        "project": str(record.get("project") or ""),
        "project_root": str(record.get("project_path") or ""),
        "xpr_path": str(record.get("xpr_path") or ""),
        "output_dir": fetched_dir or str(record.get("project_path") or ""),
        "top": str(record.get("top") or record.get("project") or ""),
        "part": str(record.get("part") or ""),
        "vivado_version": str(record.get("vivado_version") or ""),
        "current_phase": str(
            record.get("current_phase")
            or _extract_remote_phase(str(record.get("last_marker") or ""), [], state)
        ),
        "log_tail": list(record.get("log_tail") or [])[-30:],
        "timing": timing,
        "utilization": record.get("utilization") or {},
        "reports": reports[:20],
        "diagnostics": {
            "errors": 1 if status == "failed" else 0,
            "critical_warnings": 0,
            "warnings": 0,
            "all_issues": [],
            "warning_items": [],
        },
        "error_message": str(record.get("last_error") or ""),
        "tool_profile": str(record.get("tool_profile") or record.get("vivado_version") or ""),
        "memory_warnings": list(record.get("memory_warnings") or []),
        "job_role": "tcl_script" if str(record.get("target") or "") == "script" else "full_build",
        "script_label": (
            f"Linux Tcl · {host}"
            if str(record.get("target") or "") == "script"
            else f"Linux · {host}"
        ),
    }


def _schedule_active_remote_polls(
    builds: list[dict[str, Any]],
    *,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
    min_interval_sec: float = _DEFAULT_POLL_INTERVAL_SEC,
) -> None:
    """对活跃远端任务发起非阻塞后台节流刷新，绝不拖慢控制台轮询。"""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    now = time.time()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    for rec in builds:
        state = str(rec.get("state") or "").upper()
        if state not in _ACTIVE_REMOTE_STATES:
            continue
        handle = str(rec.get("handle") or "")
        if not handle:
            continue
        last_polled = float(rec.get("last_polled_at") or 0.0)
        failures = max(0, int(rec.get("poll_failures") or 0))
        eff_interval = min(_MAX_POLL_BACKOFF_SEC, min_interval_sec * (2 ** min(failures, 6)))
        if (now - last_polled) < eff_interval:
            continue
        with _POLL_LOCK:
            if len(_BG_POLL_INFLIGHT) >= _MAX_BG_POLL_CONCURRENCY:
                break
            if handle in _BG_POLL_INFLIGHT:
                continue
            _BG_POLL_INFLIGHT.add(handle)

        async def _poll_one(h: str = handle) -> None:
            try:
                await asyncio.to_thread(
                    refresh_remote_build,
                    h,
                    include_logs=True,
                    tail_lines=30,
                    config_path=config_path,
                    store_path=store_path,
                )
            except Exception as exc:
                existing = _get_store_record(h, store_path=store_path)
                if existing:
                    now_ts = time.time()
                    err_text = str(exc)
                    next_fail = max(0, int(existing.get("poll_failures") or 0)) + 1
                    existing["last_polled_at"] = now_ts
                    existing["poll_failures"] = next_fail
                    if (
                        "Remote build directory missing" in err_text
                        or "exit 44" in err_text
                        or ("Command failed with exit 1:" in err_text and next_fail >= 3)
                    ):
                        existing["state"] = "STALE"
                        existing["finished_at"] = existing.get("finished_at") or now_ts
                        existing["last_error"] = "远端构建目录已不存在或已清理（已停止轮询）"
                    else:
                        existing["last_error"] = err_text[:240]
                    with contextlib.suppress(Exception):
                        _upsert_store_record(existing, store_path=store_path)
            finally:
                with _POLL_LOCK:
                    _BG_POLL_INFLIGHT.discard(h)

        loop.create_task(_poll_one())


def build_console_remote_payload(
    *,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
    trigger_bg_poll: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[Path], list[dict[str, Any]]]:
    """供 collect_console_state 使用的纯离线快速汇总（<5ms）。

    返回 ``(remote_hosts_overview, console_remote_jobs, fetched_allowed_roots, tracked_raw)``。
    """
    hosts_overview = list_remote_hosts(config_path=config_path)
    tracked = list_tracked_remote_builds(limit=20, store_path=store_path)
    if trigger_bg_poll and tracked:
        _schedule_active_remote_polls(
            tracked, config_path=config_path, store_path=store_path
        )
    console_jobs = [to_console_remote_job(rec) for rec in tracked]
    fetched_roots: list[Path] = []
    for rec in tracked:
        fd = str(rec.get("fetched_dir") or "").strip()
        if fd:
            p = Path(fd)
            if p.is_dir():
                fetched_roots.append(p)
    hosts_overview["active_builds"] = sum(
        1 for rec in tracked if str(rec.get("state") or "").upper() in _ACTIVE_REMOTE_STATES
    )
    hosts_overview["tracked_builds"] = len(tracked)
    return hosts_overview, console_jobs, fetched_roots, tracked


def schedule_active_remote_polls(
    tracked: list[dict[str, Any]],
    *,
    config_path: Path | str | None = None,
    store_path: Path | None = None,
) -> None:
    """在主 asyncio 事件循环上触发活跃远端构建的非阻塞后台刷新。"""
    if tracked:
        _schedule_active_remote_polls(
            tracked, config_path=config_path, store_path=store_path
        )

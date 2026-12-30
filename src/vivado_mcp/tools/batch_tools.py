"""Token-frugal 托管 Vivado 批处理 Tcl 与独立 OOC 综合工具。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from typing import Any
from urllib.parse import urlencode

from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations

from vivado_mcp.batch_jobs import (
    BatchJobRegistry,
    compact_summary_from_record,
    summarize_build_target,
)
from vivado_mcp.concurrency import (
    collect_active_vivado_builds,
    evaluate_vivado_admission,
    extract_tcl_project_access,
)
from vivado_mcp.console_http import preferred_console_port
from vivado_mcp.preflight import blocked_payload, preflight_target, run_preflight, warnings_brief
from vivado_mcp.remote_bridge import (
    cancel_remote_build_job,
    fetch_remote_artifacts,
    get_default_remote_host,
    list_remote_hosts,
    list_tracked_remote_builds,
    probe_remote_host,
    read_remote_build_logs,
    refresh_remote_build,
    submit_remote_ooc_synth,
    submit_remote_tcl_build,
    submit_remote_xpr_build,
    wait_remote_ooc_synth,
)
from vivado_mcp.remote_build.core import CliError as RemoteCliError
from vivado_mcp.server import get_app_context, mcp
from vivado_mcp.system_telemetry import (
    collect_system_telemetry,
    format_memory_guard_warning,
    get_host_commit_memory,
)
from vivado_mcp.tools.console_app_tools import BUILD_CARD_URI
from vivado_mcp.xpr_build_flow import (
    build_fast_bit_first_resume_tcl,
    build_xpr_build_tcl,
)

DEFAULT_MAX_MCP_WAIT_SECONDS = 45
ENV_MAX_MCP_WAIT_SEC = "OTTER_VIVADO_MAX_MCP_WAIT_SEC"


def get_max_mcp_wait_seconds() -> int:
    """返回单次 MCP 工具调用的安全阻塞等待上限（默认 45s，防止宿主 60s -32001 超时）。

    设为 ``0`` / ``off`` / ``none`` 可显式关闭截断（仍受 1800s 总上限约束）。
    """
    raw = os.environ.get(ENV_MAX_MCP_WAIT_SEC, "").strip().lower()
    if raw in {"0", "off", "none", "false"}:
        return 0
    if raw:
        try:
            val = int(raw)
            if val <= 0:
                return 0
            return max(5, min(val, 1800))
        except ValueError:
            pass
    return DEFAULT_MAX_MCP_WAIT_SECONDS


def _clamp_mcp_wait_slice(requested: int | None) -> tuple[int | None, bool]:
    """将单次阻塞等待截断至安全 MCP 分片；返回 ``(effective_seconds, was_clamped)``。"""
    cap = get_max_mcp_wait_seconds()
    if cap <= 0:
        return requested, False
    if requested is None:
        return cap, True
    if requested > cap:
        return cap, True
    return requested, False


def _registry(ctx: Context | None) -> BatchJobRegistry:
    return get_app_context(ctx).batch_jobs


def _json_compact(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _error_json(exc: Exception) -> str:
    return _json_compact({"error": str(exc)})


async def _collect_memory_warning() -> str:
    with contextlib.suppress(Exception):
        return await asyncio.to_thread(
            lambda: format_memory_guard_warning(
                {**collect_system_telemetry(), **get_host_commit_memory()}
            )
        )
    return ""


def _apply_watch_info(
    summary: dict[str, Any],
    watch_info: dict[str, Any] | None,
    *,
    always_include_profile: bool = False,
) -> dict[str, Any]:
    if not watch_info:
        return summary
    ev = watch_info.get("event")
    is_alert = ev in {"stalled", "early_error", "memory_critical"}
    is_wait_state = bool(summary.get("wait_timed_out")) or is_alert or always_include_profile
    if is_wait_state and watch_info.get("watch_profile"):
        summary["watch_profile"] = watch_info["watch_profile"]
    if is_alert:
        summary["watch_event"] = ev
        if watch_info.get("alert_reason"):
            summary["watch_reason"] = watch_info["alert_reason"]
        if watch_info.get("error_lines"):
            summary["early_error_lines"] = watch_info["error_lines"]
        if watch_info.get("cpu_pct") is not None:
            summary["cpu_pct"] = watch_info["cpu_pct"]
    return summary


def _console_url(ctx: Context | None, job_id: str = "") -> str:
    """构造独立控制台深链接 URL（优先使用已启动的本机服务地址，否则回落到默认固定端口）。"""
    base = ""
    with contextlib.suppress(Exception):
        app_ctx = get_app_context(ctx)
        srv = getattr(app_ctx, "console_http", None)
        url = getattr(srv, "url", "") if srv is not None else ""
        if isinstance(url, str) and url.startswith("http://127.0.0.1:"):
            base = url
        else:
            shared = getattr(app_ctx, "console_shared_url", "")
            if isinstance(shared, str) and shared.startswith("http://127.0.0.1:"):
                base = shared
    if not base:
        port = preferred_console_port()
        if port > 0:
            base = f"http://127.0.0.1:{port}/"
    if not base:
        return ""
    base = base.rstrip("/") + "/"
    if job_id:
        return f"{base}?{urlencode({'job': job_id})}"
    return base


def _console_hint(ctx: Context | None, job_id: str = "") -> str:
    """只读检查控制台是否已在运行，返回深链接 URL 或打开提示（零副作用）。"""
    with contextlib.suppress(Exception):
        app_ctx = get_app_context(ctx)
        srv = getattr(app_ctx, "console_http", None)
        url = getattr(srv, "url", "") if srv is not None else ""
        if isinstance(url, str) and url.startswith("http://127.0.0.1:"):
            return f"控制台实时查看: {_console_url(ctx, job_id)}"
        shared = getattr(app_ctx, "console_shared_url", "")
        if isinstance(shared, str) and shared.startswith("http://127.0.0.1:"):
            return f"控制台实时查看: {_console_url(ctx, job_id)}"
    return "可调用 open_vivado_console 查看实时进度与日志"


def _build_watch_cmd(job_id: str) -> str:
    """构造零 Token 只读 watch 守护命令，供宿主原生异步任务精准唤醒。"""
    py = sys.executable or "python"
    py_quoted = f'"{py}"' if " " in py else py
    return f"{py_quoted} -B -m vivado_mcp watch --job {job_id}"


async def _evaluate_start_admission(
    ctx: Context | None,
    *,
    tcl_file: str | None = None,
    tcl_content: str | None = None,
    cwd: str | None = None,
    tcl_args: list[str] | None = None,
    kind: str = "batch_tcl",
) -> dict[str, Any] | None:
    """启动 Vivado 前评估同工程冲突与跨工程内存并发安全度（<25ms，出错时静默放行）。"""
    try:
        app_ctx = get_app_context(ctx)
        registry = app_ctx.batch_jobs
        shared_reg = getattr(app_ctx, "shared_registry", None)
        from vivado_mcp.shared_registry import detect_client_source
        from vivado_mcp.tools.console_app_tools import _build_known_eda_pids

        access = await asyncio.to_thread(
            extract_tcl_project_access,
            tcl_content or "",
            tcl_path=tcl_file,
            cwd=cwd,
            tcl_args=tcl_args,
            kind=kind,
        )
        sessions: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            sessions = await app_ctx.session_manager.list_sessions(probe_external=False)
        jobs = await asyncio.to_thread(registry.list_jobs, limit=12)
        remote_runs = (
            await asyncio.to_thread(shared_reg.list_remote_runs, exclude_owner_pid=None)
            if shared_reg is not None
            else []
        )
        known_pids, has_attached_gui = _build_known_eda_pids(
            sessions, jobs, remote_runs, detect_client_source()
        )
        telemetry = await asyncio.to_thread(
            collect_system_telemetry, known_pids, has_attached_gui=has_attached_gui
        )
        commit_mem = await asyncio.to_thread(get_host_commit_memory)
        active_builds = await asyncio.to_thread(
            collect_active_vivado_builds,
            batch_jobs=jobs,
            remote_runs=remote_runs,
            sessions=sessions,
            telemetry=telemetry,
            jobs_dir=registry.jobs_dir,
        )
        admission = evaluate_vivado_admission(
            active_builds=active_builds,
            ram_avail_gb=telemetry.get("ram_avail_gb"),
            commit_avail_gb=commit_mem.get("commit_avail_gb"),
            cpu_count=int(telemetry.get("cpu_count") or 8),
            orphan_count=int(telemetry.get("orphan_count") or 0),
            target_project_root=access["project_root"],
            access_mode=access["access_mode"],
        )
        admission["access"] = access
        admission["ram_avail_gb"] = telemetry.get("ram_avail_gb")
        admission["commit_avail_gb"] = commit_mem.get("commit_avail_gb")
        return admission
    except Exception:
        return None


def _format_admission_block_json(admission: dict[str, Any]) -> str:
    blocker = admission.get("blocker") or {}
    payload: dict[str, Any] = {
        "error": admission.get("reason") or "并发准入检查未通过",
        "verdict": admission.get("verdict") or "blocked",
        "can_start": False,
        "ram_avail_gb": admission.get("ram_avail_gb"),
        "commit_avail_gb": admission.get("commit_avail_gb"),
    }
    if blocker:
        payload["blocker"] = {
            "proj": blocker.get("proj") or "",
            "path": blocker.get("path_short") or blocker.get("project_root") or "",
            "client": blocker.get("client") or "",
            "pid": blocker.get("pid"),
            "job_id": blocker.get("job_id") or "",
            "phase": blocker.get("phase") or "",
        }
        if blocker.get("watch_cmd"):
            payload["watch_cmd"] = blocker["watch_cmd"]
            payload["next_action"] = (
                "请先异步执行 watch_cmd 等待同工程任务完成后再重试；"
                "若目标是不同工程或只读 .dcp 分析则可直接并行。"
            )
    return _json_compact(payload)


def _attach_parallel_info(
    summary: dict[str, Any],
    admission: dict[str, Any] | None,
    *,
    max_bytes: int | None = None,
) -> None:
    if not admission:
        return
    if admission.get("verdict") != "safe_parallel":
        return
    others = [
        f"{b.get('proj') or 'Vivado'}({b.get('client') or '外部'})"
        for b in (admission.get("parallel_with") or [])[:2]
    ]
    info: dict[str, Any] = {
        "verdict": "safe_parallel",
        "rec_jobs": admission.get("recommended_jobs"),
    }
    if others:
        info["others"] = others
    summary["parallel_info"] = info
    if max_bytes is not None and len(_json_compact(summary).encode("utf-8")) > max_bytes:
        info.pop("others", None)
        if len(_json_compact(summary).encode("utf-8")) > max_bytes:
            summary.pop("parallel_info", None)


def _resolve_execution_host(
    explicit_host: str | None,
    *,
    has_local_vivado_path: bool = False,
    allow_default: bool = True,
) -> tuple[str | None, bool]:
    """解析目标执行主机，返回 ``(remote_host_or_None, is_explicit)``。

    - ``"local"``：强制本机 Windows 执行；
    - 非空且非 ``"auto"``：显式指定 Linux 主机（不可达时报错，不静默回退）；
    - 省略或 ``"auto"``：未显式指定本机 ``vivado_path`` 且允许默认远端时，选用 ``default_host``。
    """
    raw = str(explicit_host or "").strip()
    low = raw.lower()
    if low == "local":
        return None, True
    if raw and low != "auto":
        return raw, True
    if has_local_vivado_path or not allow_default:
        return None, False
    default_host = get_default_remote_host()
    return (default_host, False) if default_host else (None, False)


def _attach_remote_watch_hint(res: dict[str, Any], ctx: Context = None) -> dict[str, Any]:
    handle = str(res.get("handle") or "").strip()
    if handle:
        curl = _console_url(ctx, f"remote:{handle}")
        if curl:
            res["console_url"] = curl
        if res.get("still_running") and not res.get("next_poll_hint"):
            res["next_poll_hint"] = (
                "任务已提交至远端 Linux 主机（零本机负载）；请异步执行 watch_cmd 零 Token 精准唤醒，"
                f"或调用 remote_build(action='status', handle='{handle}') 查询；完成后调用 "
                f"remote_build(action='fetch', handle='{handle}') 拉回产物。"
            )
    return res


@mcp.tool(meta={"ui": {"resourceUri": BUILD_CARD_URI}})
async def run_batch_tcl(
    tcl_file: str | None = None,
    tcl_content: str | None = None,
    cwd: str | None = None,
    output_dir: str | None = None,
    vivado_path: str | None = None,
    profile: str | None = None,
    tcl_args: list[str] | None = None,
    timeout_seconds: int | None = None,
    wait: bool = True,
    max_cw_items: int = 8,
    notrace: bool = True,
    stall_seconds: int | None = None,
    fail_fast: bool = True,
    mem_guard: bool = True,
    allow_destructive_create_project: bool = False,
    goal: str | None = None,
    xpr_build: dict[str, Any] | None = None,
    skip_preflight: bool = False,
    ctx: Context = None,
) -> str:
    """托管运行 ``vivado -mode batch``，返回紧凑摘要；长构建 ``wait=False`` 后挂 ``watch_cmd``。
    免手写 Tcl：``xpr_build={xpr, from, to_step, export_xsa, incremental, route_mode, host}``
    （配置 ``default_host`` 时 ``host`` 省略/``auto`` 默认优先走 Linux 主机，``host="local"`` 强制本机）。"""
    try:
        heap_retry_tcl: str | None = None
        remote_fallback_reason = ""
        if xpr_build:
            if tcl_file or tcl_content:
                raise ValueError("xpr_build 时不要再传 tcl_file/tcl_content")
            spec = dict(xpr_build)
            if not spec.get("xpr"):
                raise ValueError("xpr_build 需要 xpr（.xpr 工程路径）")
            start = str(spec.get("from") or spec.get("start") or "auto")
            start_norm = start.strip().lower()
            remote_host, host_explicit = _resolve_execution_host(
                spec.get("host"),
                has_local_vivado_path=bool(vivado_path),
                allow_default=(start_norm != "impl"),
            )
            if remote_host:
                rem_target = str(spec.get("target") or spec.get("to_step") or "bitstream")
                rem_ref = spec.get("reference")
                if rem_ref is None and str(spec.get("incremental") or "").lower() == "auto":
                    rem_ref = "auto"
                try:
                    res = await asyncio.to_thread(
                        submit_remote_xpr_build,
                        remote_host,
                        spec["xpr"],
                        workspace=spec.get("workspace"),
                        target=rem_target,
                        reference=rem_ref,
                        jobs=spec.get("jobs"),
                        vivado_version=spec.get("vivado_version"),
                        tool_profile=spec.get("tool_profile") or profile,
                        generics=spec.get("generics"),
                        verilog_defines=spec.get("verilog_defines"),
                        artifact_suffix=str(spec.get("artifact_suffix") or ""),
                        goal=goal or "",
                        skip_preflight=skip_preflight,
                    )
                    return _json_compact(_attach_remote_watch_hint(res, ctx))
                except (RemoteCliError, OSError) as rem_exc:
                    if host_explicit:
                        raise
                    remote_fallback_reason = (
                        f"默认远端 {remote_host} 不可用或不兼容，已自动回退本机: {rem_exc}"
                    )[:280]
            to_step = str(spec.get("to_step") or "write_bitstream")
            incremental = str(spec.get("incremental") or "keep")
            route_mode = str(spec.get("route_mode") or "safe")
            route_threads = int(spec.get("route_threads") or 4)
            tcl_content = build_xpr_build_tcl(
                spec["xpr"],
                start=start,
                to_step=to_step,
                export_xsa=bool(spec.get("export_xsa", False)),
                xsa_path=spec.get("xsa_path"),
                jobs=spec.get("jobs"),
                incremental=incremental,
                route_mode=route_mode,
                route_threads=route_threads,
                generics=spec.get("generics"),
                verilog_defines=spec.get("verilog_defines"),
                artifact_suffix=str(spec.get("artifact_suffix") or ""),
            )
            if route_mode.strip().lower() == "fast_bit_first" and to_step != "synth":
                eff_resume_step = (
                    "write_bitstream"
                    if to_step in {"bit", "bitstream", "write_bitstream"}
                    else to_step
                )
                heap_retry_tcl = build_fast_bit_first_resume_tcl(
                    spec["xpr"],
                    to_step=eff_resume_step,
                    export_xsa=bool(spec.get("export_xsa", False)),
                    xsa_path=spec.get("xsa_path"),
                )
            mode_tag = f" {route_mode}" if route_mode != "safe" else ""
            inc_tag = f" incr={incremental}" if incremental != "keep" else ""
            goal = goal or f"xpr_build from={start} to={to_step}{mode_tag}{inc_tag}"
        preflight_res: dict[str, Any] | None = None
        if not skip_preflight:
            target = preflight_target(
                xpr_build=xpr_build,
                tcl_file=tcl_file,
                tcl_content=tcl_content,
                cwd=cwd,
                tcl_args=tcl_args,
            )
            if target:
                preflight_res = await asyncio.to_thread(
                    run_preflight, target[0], start=target[1]
                )
                if preflight_res.get("errors"):
                    return _json_compact(blocked_payload(preflight_res))
        cw_limit = max(0, min(int(max_cw_items), 50))
        requested_wait = (
            None
            if timeout_seconds is None
            else max(1, min(int(timeout_seconds), 1800))
        )
        wait_limit, wait_clamped = _clamp_mcp_wait_slice(requested_wait)
        registry = _registry(ctx)
        admission = await _evaluate_start_admission(
            ctx,
            tcl_file=tcl_file,
            tcl_content=tcl_content,
            cwd=cwd,
            tcl_args=tcl_args,
            kind="batch_tcl",
        )
        if admission and not admission.get("can_start", True):
            if admission.get("verdict") == "conflict_same_project" or mem_guard:
                return _format_admission_block_json(admission)
        job = await registry.start_batch_tcl(
            tcl_file=tcl_file,
            tcl_content=tcl_content,
            cwd=cwd,
            output_dir=output_dir,
            vivado_path=vivado_path,
            profile=profile,
            tcl_args=tcl_args,
            notrace=notrace,
            allow_destructive_create_project=allow_destructive_create_project,
            goal=goal,
            heap_crash_retry_tcl=heap_retry_tcl,
        )
        timed_out = False
        watch_info: dict[str, Any] | None = None
        if wait and job.status == "running":
            job, timed_out, watch_info = await registry.wait_job_ex(
                job.job_id,
                wait_limit,
                ctx=ctx,
                stall_seconds=stall_seconds,
                fail_fast=fail_fast,
                mem_guard=mem_guard,
            )
        record = job.to_dict()
        if timed_out:
            record["wait_timed_out"] = True
        summary = compact_summary_from_record(record, max_cw_items=cw_limit)
        _apply_watch_info(summary, watch_info)
        console_url = _console_url(ctx, job.job_id)
        if console_url:
            summary["console_url"] = console_url
        if summary.get("status") == "running":
            summary["console_hint"] = _console_hint(ctx, job.job_id)
            summary["watch_cmd"] = _build_watch_cmd(job.job_id)
            summary["still_running"] = True
            slice_sec = wait_limit or DEFAULT_MAX_MCP_WAIT_SECONDS
            if timed_out and wait_clamped:
                summary["wait_clamped_to"] = slice_sec
            summary["next_poll_hint"] = (
                "任务仍在后台运行（未取消）；请异步执行 watch_cmd 零 Token 精准唤醒，"
                f"或调用 get_batch_job(job_id='{job.job_id}', wait_seconds={slice_sec}) 续等；"
                "切勿仅回复纯文本结束本轮。"
            )
        mem_warn = await _collect_memory_warning()
        if mem_warn:
            summary["memory_warning"] = mem_warn
        pf_brief = warnings_brief(preflight_res) if preflight_res else None
        if pf_brief:
            summary["preflight"] = pf_brief
        if remote_fallback_reason:
            summary["execution_host"] = "local"
            summary["remote_fallback_reason"] = remote_fallback_reason
        _attach_parallel_info(summary, admission, max_bytes=2000)
        return _json_compact(summary)
    except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        return _error_json(exc)


@mcp.tool(meta={"ui": {"resourceUri": BUILD_CARD_URI}})
async def run_ooc_synth(
    top: str,
    part: str,
    files: list[str],
    include_dirs: list[str] | None = None,
    defines: dict[str, Any] | list[str] | None = None,
    generics: dict[str, Any] | list[str] | None = None,
    clock_port: str | None = None,
    clock_period_ns: float | None = None,
    synth_args: list[str] | None = None,
    output_dir: str | None = None,
    vivado_path: str | None = None,
    profile: str | None = None,
    host: str | None = None,
    timeout_seconds: int | None = None,
    wait: bool = True,
    stall_seconds: int | None = None,
    fail_fast: bool = True,
    mem_guard: bool = True,
    goal: str | None = None,
    ctx: Context = None,
) -> str:
    """独立 Out-of-Context 综合（无需 .xpr），支持 ``host``（默认走配置的 Linux ``default_host``，
    传 ``host="local"`` 强制本机）、``profile``、``goal`` 与早醒，返回紧凑摘要。"""
    try:
        requested_wait = (
            None
            if timeout_seconds is None
            else max(1, min(int(timeout_seconds), 1800))
        )
        wait_limit, wait_clamped = _clamp_mcp_wait_slice(requested_wait)
        remote_fallback_reason = ""
        remote_host, host_explicit = _resolve_execution_host(
            host,
            has_local_vivado_path=bool(vivado_path),
            allow_default=True,
        )
        if remote_host:
            try:
                res = await asyncio.to_thread(
                    submit_remote_ooc_synth,
                    remote_host,
                    top=top,
                    part=part,
                    files=files,
                    include_dirs=include_dirs,
                    defines=defines,
                    generics=generics,
                    clock_port=clock_port,
                    clock_period_ns=clock_period_ns,
                    synth_args=synth_args,
                    profile=profile,
                    goal=goal or "",
                )
                if wait and res.get("handle"):
                    slice_sec = wait_limit or DEFAULT_MAX_MCP_WAIT_SECONDS
                    res = await asyncio.to_thread(
                        wait_remote_ooc_synth,
                        res["handle"],
                        wait_seconds=slice_sec,
                        output_dir=output_dir,
                        top=top,
                        part=part,
                        host=remote_host,
                        watch_cmd=res.get("watch_cmd", ""),
                    )
                    if res.get("still_running") and wait_clamped:
                        res["wait_clamped_to"] = slice_sec
                return _json_compact(_attach_remote_watch_hint(res, ctx))
            except (RemoteCliError, OSError) as rem_exc:
                if host_explicit:
                    raise
                remote_fallback_reason = (
                    f"默认远端 {remote_host} 不可用或不兼容，已自动回退本机: {rem_exc}"
                )[:280]

        registry = _registry(ctx)
        admission = await _evaluate_start_admission(ctx, kind="ooc_synth")
        if admission and not admission.get("can_start", True) and mem_guard:
            return _format_admission_block_json(admission)
        job = await registry.start_ooc_synth(
            top=top,
            part=part,
            files=files,
            include_dirs=include_dirs,
            defines=defines,
            generics=generics,
            clock_port=clock_port,
            clock_period_ns=clock_period_ns,
            synth_args=synth_args,
            output_dir=output_dir,
            vivado_path=vivado_path,
            profile=profile,
            goal=goal,
        )
        timed_out = False
        watch_info: dict[str, Any] | None = None
        if wait and job.status == "running":
            job, timed_out, watch_info = await registry.wait_job_ex(
                job.job_id,
                wait_limit,
                ctx=ctx,
                stall_seconds=stall_seconds,
                fail_fast=fail_fast,
                mem_guard=mem_guard,
            )
        record = job.to_dict()
        if timed_out:
            record["wait_timed_out"] = True
        summary = compact_summary_from_record(record, max_cw_items=8)
        _apply_watch_info(summary, watch_info)
        console_url = _console_url(ctx, job.job_id)
        if console_url:
            summary["console_url"] = console_url
        if summary.get("status") == "running":
            summary["console_hint"] = _console_hint(ctx, job.job_id)
            summary["watch_cmd"] = _build_watch_cmd(job.job_id)
            summary["still_running"] = True
            slice_sec = wait_limit or DEFAULT_MAX_MCP_WAIT_SECONDS
            if timed_out and wait_clamped:
                summary["wait_clamped_to"] = slice_sec
            summary["next_poll_hint"] = (
                "OOC 综合仍在后台运行（未取消）；请异步执行 watch_cmd 零 Token 精准唤醒，"
                f"或调用 get_batch_job(job_id='{job.job_id}', wait_seconds={slice_sec}) 续等；"
                "切勿仅回复纯文本结束本轮。"
            )
        mem_warn = await _collect_memory_warning()
        if mem_warn:
            summary["memory_warning"] = mem_warn
        if remote_fallback_reason:
            summary["execution_host"] = "local"
            summary["remote_fallback_reason"] = remote_fallback_reason
        _attach_parallel_info(summary, admission, max_bytes=2000)
        return _json_compact(summary)
    except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        return _error_json(exc)


@mcp.tool()
async def get_batch_job(
    job_id: str | None = None,
    wait_seconds: int = 0,
    log_tail_lines: int = 25,
    cancel: bool = False,
    stall_seconds: int | None = None,
    fail_fast: bool = True,
    mem_guard: bool = True,
    ctx: Context = None,
) -> str:
    """查询、等待（<=45s 或用 ``vivado-mcp watch``，含早错/卡死/内存早醒）
    或取消批处理任务。"""
    try:
        registry = _registry(ctx)
        tail_limit = max(0, min(int(log_tail_lines), 200))
        if job_id is None or not str(job_id).strip():
            items = []
            for raw in registry.list_jobs(limit=20):
                timing = raw.get("timing") or {}
                diag = raw.get("diagnostics") or {}
                items.append(
                    {
                        "job_id": raw.get("job_id", ""),
                        "kind": raw.get("kind", ""),
                        "status": raw.get("status", ""),
                        "top": raw.get("top", ""),
                        "part": raw.get("part", ""),
                        "exit_code": raw.get("exit_code"),
                        "elapsed_sec": raw.get("elapsed_sec"),
                        "current_phase": raw.get("current_phase", ""),
                        "wns": timing.get("wns"),
                        "errors": diag.get("errors", 0),
                        "critical_warnings": diag.get("critical_warnings", 0),
                    }
                )
            return _json_compact({"count": len(items), "jobs": items})

        jid = str(job_id).strip()
        timed_out = False
        wait_limit = 0
        wait_clamped = False
        watch_info: dict[str, Any] | None = None
        if cancel:
            job = await registry.cancel_job(jid)
        else:
            requested_wait = max(0, min(int(wait_seconds), 1800))
            if requested_wait > 0:
                clamped_val, wait_clamped = _clamp_mcp_wait_slice(requested_wait)
                wait_limit = clamped_val if clamped_val is not None else requested_wait
            if wait_limit > 0:
                job, timed_out, watch_info = await registry.wait_job_ex(
                    jid,
                    wait_limit,
                    ctx=ctx,
                    stall_seconds=stall_seconds,
                    fail_fast=fail_fast,
                    mem_guard=mem_guard,
                )
            else:
                found = registry.get_job(jid, log_tail_lines=tail_limit)
                if found is None:
                    raise KeyError(jid)
                job = found

        if tail_limit > 0:
            job = registry.get_job(jid, log_tail_lines=tail_limit) or job
        record = job.to_dict()
        if timed_out:
            record["wait_timed_out"] = True
        summary = compact_summary_from_record(
            record,
            max_cw_items=8,
            include_log_tail=tail_limit > 0,
        )
        _apply_watch_info(summary, watch_info, always_include_profile=wait_limit > 0)
        console_url = _console_url(ctx, jid)
        if console_url:
            summary["console_url"] = console_url
        if summary.get("status") == "running":
            summary["still_running"] = True
            summary["watch_cmd"] = _build_watch_cmd(jid)
            slice_sec = wait_limit or DEFAULT_MAX_MCP_WAIT_SECONDS
            if timed_out and wait_clamped:
                summary["wait_clamped_to"] = slice_sec
            summary["next_poll_hint"] = (
                "任务仍在后台运行（未取消）；请异步执行 watch_cmd 零 Token 精准唤醒，"
                f"或调用 get_batch_job(job_id='{jid}', wait_seconds={slice_sec}) 续等；"
                "切勿仅回复纯文本结束本轮。"
            )
        if tail_limit == 0:
            summary.pop("log_tail", None)
        elif "log_tail" not in summary:
            summary["log_tail"] = []
        if job.phases:
            summary["recent_phases"] = [p.get("text", "") for p in job.phases[-6:]]
        return _json_compact(summary)
    except KeyError:
        return _json_compact({"error": f"未找到批处理任务: {job_id}"})
    except (ValueError, RuntimeError, OSError) as exc:
        return _error_json(exc)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def get_build_summary(
    target: str | None = None,
    run_name: str = "impl_1",
    ctx: Context = None,
) -> str:
    """跨 Agent 构建总览（target=None，<1KB JSON）或单目标签核指标提取
    （.xpr/.runs/OOC，<700B JSON）。"""
    try:
        if target is not None and str(target).strip():
            summary = await asyncio.to_thread(
                summarize_build_target,
                str(target).strip(),
                run_name=run_name,
            )
            return _json_compact(summary)

        app_ctx = get_app_context(ctx)
        registry = app_ctx.batch_jobs
        shared_reg = getattr(app_ctx, "shared_registry", None)

        from vivado_mcp.shared_registry import detect_client_source
        from vivado_mcp.tools.console_app_tools import _build_known_eda_pids

        async def _safe_local_sessions() -> list[dict[str, Any]]:
            try:
                return await app_ctx.session_manager.list_sessions(probe_external=False)
            except Exception:
                return []

        sessions_task = asyncio.create_task(_safe_local_sessions())
        jobs_task = asyncio.to_thread(registry.list_jobs, limit=12)
        remote_task = (
            asyncio.to_thread(shared_reg.list_remote_runs, exclude_owner_pid=None)
            if shared_reg is not None
            else asyncio.sleep(0, result=[])
        )
        sessions, jobs, remote_runs = await asyncio.gather(
            sessions_task, jobs_task, remote_task
        )
        known_pids, has_attached_gui = _build_known_eda_pids(
            sessions, jobs, remote_runs, detect_client_source()
        )
        telemetry = await asyncio.to_thread(
            collect_system_telemetry,
            known_pids,
            has_attached_gui=has_attached_gui,
        )
        commit_mem = await asyncio.to_thread(get_host_commit_memory)
        active_builds = await asyncio.to_thread(
            collect_active_vivado_builds,
            batch_jobs=jobs,
            remote_runs=remote_runs,
            sessions=sessions,
            telemetry=telemetry,
            jobs_dir=registry.jobs_dir,
        )
        admission = evaluate_vivado_admission(
            active_builds=active_builds,
            ram_avail_gb=telemetry.get("ram_avail_gb"),
            commit_avail_gb=commit_mem.get("commit_avail_gb"),
            cpu_count=int(telemetry.get("cpu_count") or 8),
            orphan_count=int(telemetry.get("orphan_count") or 0),
        )

        compact_runs = [
            {
                "client": r.get("client") or "",
                "owner": r.get("owner_pid"),
                "alive": bool(r.get("alive")),
                "sid": r.get("session_id") or "",
                "proj": r.get("project_name") or "",
                "run": r.get("run_name") or "",
                "status": r.get("status") or "",
                "prog": r.get("progress"),
                "wns": (r.get("timing") or {}).get("wns"),
            }
            for r in (remote_runs or [])[:8]
        ]
        compact_jobs = [
            {
                "id": j.get("job_id") or "",
                "client": j.get("client") or "",
                "owner": j.get("owner_pid") or 0,
                "local": bool(j.get("is_local_owner")),
                "status": j.get("status") or "",
                "top": j.get("top") or "",
                "wns": (j.get("timing") or {}).get("wns"),
                "err": (j.get("diagnostics") or {}).get("errors"),
            }
            for j in (jobs or [])[:8]
        ]
        compact_active = [
            {
                "proj": b.get("proj") or "",
                "path": b.get("path_short") or "",
                "mode": b.get("mode") or "",
                "client": b.get("client") or "",
                "pid": b.get("pid"),
                "job": b.get("job_id") or "",
            }
            for b in active_builds[:4]
        ]
        ram_info: dict[str, Any] = {
            "used_gb": telemetry.get("ram_used_gb"),
            "avail_gb": telemetry.get("ram_avail_gb"),
            "pct": telemetry.get("ram_pct"),
        }
        if commit_mem.get("commit_avail_gb") is not None:
            ram_info["commit_avail_gb"] = commit_mem.get("commit_avail_gb")

        overview: dict[str, Any] = {
            "ram": ram_info,
            "vivado": telemetry.get("vivado_count", 0),
            "orphans": telemetry.get("orphan_count", 0),
            "concurrency": {
                "verdict": admission["verdict"],
                "rec_jobs": admission["recommended_jobs"],
                "other_proj_ok": bool(admission["can_start"]),
                "same_proj_ok": False,
            },
            "runs": compact_runs,
            "jobs": compact_jobs,
        }
        if compact_active:
            overview["active_projects"] = compact_active

        def _bytes(obj: dict[str, Any]) -> int:
            return len(_json_compact(obj).encode("utf-8"))

        while _bytes(overview) >= 1000 and (overview["runs"] or overview["jobs"]):
            if len(overview["jobs"]) >= len(overview["runs"]) and overview["jobs"]:
                overview["jobs"].pop()
            elif overview["runs"]:
                overview["runs"].pop()
        if _bytes(overview) >= 1000 and overview.get("active_projects"):
            while _bytes(overview) >= 1000 and len(overview["active_projects"]) > 1:
                overview["active_projects"].pop()
        return _json_compact(overview)
    except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        return _error_json(exc)


@mcp.tool()
async def remote_build(
    action: str = "hosts",
    host: str = "",
    project: str = "",
    handle: str = "",
    options: dict[str, Any] | None = None,
    ctx: Context = None,
) -> str:
    """Linux 远程 Vivado（同步 18765 控制台）。
    action: hosts/probe/submit/run_tcl/status/fetch/logs/cancel；
    options: target/tool_profile/manifest/tcl_file/inputs/arguments/part/jobs/workspace/output_dir/goal。"""
    try:
        opts = dict(options or {})
        act = (action or "hosts").strip().lower()
        target = str(opts.get("target") or "bitstream")
        reference = opts.get("reference")
        workspace = opts.get("workspace")
        jobs = opts.get("jobs")
        output_dir = opts.get("output_dir") or opts.get("dest") or opts.get("destination")
        tail_lines = int(opts.get("tail_lines") or opts.get("lines") or 40)
        goal = str(opts.get("goal") or "")
        skip_preflight = bool(opts.get("skip_preflight", False))
        tool_profile = opts.get("tool_profile")
        vivado_version = opts.get("vivado_version")
        if act == "hosts":
            data = await asyncio.to_thread(list_remote_hosts)
            tracked = await asyncio.to_thread(list_tracked_remote_builds, host=host, limit=10)
            data["recent_builds"] = [
                {
                    "handle": b.get("handle", ""),
                    "host": b.get("host", ""),
                    "project": b.get("project", ""),
                    "state": b.get("state", ""),
                    "target": b.get("target", ""),
                    "tool_profile": b.get("tool_profile", ""),
                    "fetched_dir": b.get("fetched_dir", ""),
                }
                for b in tracked
            ]
            return _json_compact(data)
        if act == "probe":
            eff_host = (host or "").strip() or (get_default_remote_host() or "")
            if not eff_host:
                raise ValueError("action=probe 需要 host（或在 remote-hosts.local.json 配 default_host）")
            return _json_compact(
                await asyncio.to_thread(
                    probe_remote_host,
                    eff_host,
                    vivado_version=vivado_version,
                    tool_profile=tool_profile,
                    part=str(opts.get("part") or ""),
                )
            )
        if act == "submit":
            if opts.get("manifest") or (project and project.strip().lower().endswith(".json")):
                raise ValueError("检测到 manifest (.json)，请改用 action='run_tcl'")
            eff_host = (host or "").strip() or (get_default_remote_host() or "")
            if not eff_host or not project or not project.strip():
                raise ValueError("action=submit 需要 host（或 default_host）和 project（工程目录或 .xpr）")
            res = await asyncio.to_thread(
                submit_remote_xpr_build,
                eff_host,
                project.strip(),
                workspace=workspace,
                target=target,
                reference=reference,
                jobs=jobs,
                vivado_version=vivado_version,
                tool_profile=tool_profile,
                generics=opts.get("generics"),
                verilog_defines=opts.get("verilog_defines"),
                artifact_suffix=str(opts.get("artifact_suffix") or ""),
                goal=goal,
                skip_preflight=skip_preflight,
            )
            return _json_compact(_attach_remote_watch_hint(res, ctx))
        if act in {"run_tcl", "run-tcl"}:
            eff_host = (host or "").strip() or (get_default_remote_host() or "")
            if not eff_host:
                raise ValueError("action=run_tcl 需要 host（或在 remote-hosts.local.json 配 default_host）")
            manifest = opts.get("manifest") or (
                project.strip() if project and project.strip().lower().endswith(".json") else None
            )
            tcl_file = opts.get("tcl_file") or (
                project.strip() if project and project.strip().lower().endswith(".tcl") else None
            )
            res = await asyncio.to_thread(
                submit_remote_tcl_build,
                eff_host,
                manifest=manifest,
                tcl_file=tcl_file,
                name=str(opts.get("name") or ""),
                vivado_version=vivado_version,
                tool_profile=tool_profile,
                inputs=opts.get("inputs"),
                arguments=opts.get("arguments"),
                part=str(opts.get("part") or ""),
                root_dir=opts.get("root_dir"),
                workspace=workspace,
                jobs=jobs,
                goal=goal,
            )
            return _json_compact(_attach_remote_watch_hint(res, ctx))
        if act == "status":
            if handle and handle.strip():
                res = await asyncio.to_thread(
                    refresh_remote_build,
                    handle.strip(),
                    include_logs=True,
                    tail_lines=max(10, min(tail_lines, 200)),
                )
                curl = _console_url(ctx, f"remote:{res['handle']}")
                if curl:
                    res["console_url"] = curl
                return _json_compact(res)
            tracked = await asyncio.to_thread(list_tracked_remote_builds, host=host, limit=20)
            return _json_compact(
                {
                    "count": len(tracked),
                    "builds": [
                        {
                            "handle": b.get("handle", ""),
                            "host": b.get("host", ""),
                            "project": b.get("project", ""),
                            "state": b.get("state", ""),
                            "current_phase": b.get("current_phase", ""),
                            "fetched_dir": b.get("fetched_dir", ""),
                        }
                        for b in tracked
                    ],
                }
            )
        if act == "fetch":
            if not handle or not handle.strip():
                raise ValueError("action=fetch 需要 handle")
            fetch_kwargs: dict[str, Any] = {"output_dir": output_dir}
            if "extract" in opts:
                fetch_kwargs["extract"] = bool(opts.get("extract"))
            res = await asyncio.to_thread(
                fetch_remote_artifacts,
                handle.strip(),
                **fetch_kwargs,
            )
            ignored = sorted(set(opts) - {"output_dir", "dest", "destination", "extract"})
            if ignored and isinstance(res, dict):
                res = {**res, "ignored_options": ignored}
            return _json_compact(res)
        if act == "logs":
            if not handle or not handle.strip():
                raise ValueError("action=logs 需要 handle")
            res = await asyncio.to_thread(
                read_remote_build_logs,
                handle.strip(),
                tail_lines=max(10, min(tail_lines, 300)),
            )
            return _json_compact(res)
        if act == "cancel":
            if not handle or not handle.strip():
                raise ValueError("action=cancel 需要 handle")
            res = await asyncio.to_thread(cancel_remote_build_job, handle.strip())
            return _json_compact(res)
        raise ValueError(
            f"不支持的 remote_build action: {action!r}"
            "（可选 hosts/probe/submit/run_tcl/status/fetch/logs/cancel）"
        )
    except Exception as exc:
        return _error_json(exc)

"""CLI entry point for registered Vivado batch runs (`vivado-mcp run-batch`).

Designed for swarm workers, shell-only agents, and scripts that lack MCP tools:
- Registers the build in BatchJobRegistry (so the 18765 Console shows live progress,
  ETA, hierarchy resources, and concurrency locks).
- Uses file-backed stdout.log / stderr.log (never anonymous pipes), preventing Windows
  4-8 KB pipe deadlocks and allowing safe `--detach` background execution.
- In default wait mode, runs `watch_target_async` cooperatively on the SAME asyncio
  event loop (never blocking with `subprocess.run`), streams compact progress bars to
  stderr, and prints final structured JSON to stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from vivado_mcp.batch_jobs import BatchJobRegistry
from vivado_mcp.console_http import preferred_console_port
from vivado_mcp.preflight import blocked_payload, preflight_target, run_preflight, warnings_brief
from vivado_mcp.remote_bridge import (
    get_default_remote_host,
    submit_remote_tcl_build,
    submit_remote_xpr_build,
)
from vivado_mcp.remote_build.core import CliError as RemoteCliError
from vivado_mcp.watch_cli import (
    _NON_TTY_HEARTBEAT_SEC,
    _parse_auto_or_int,
    _progress_change_signature,
    format_terminal_progress_bar,
)
from vivado_mcp.watch_engine import watch_target_async
from vivado_mcp.xpr_build_flow import (
    XPR_ROUTE_MODES,
    build_fast_bit_first_resume_tcl,
    build_xpr_build_tcl,
)


class _RunBatchArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)


def add_run_batch_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--tcl", help="要执行的 Vivado Tcl 脚本路径（与 --flow 二选一）。")
    parser.add_argument(
        "--flow",
        choices=("xpr_build",),
        help="内置流程：xpr_build 按 --xpr 生成工程构建 Tcl（不必手写）。",
    )
    parser.add_argument("--xpr", help="--flow xpr_build 的 .xpr 工程路径。")
    parser.add_argument(
        "--from",
        dest="flow_from",
        default="auto",
        choices=("auto", "synth", "impl"),
        help="auto=综合过期才重综；synth=强制全编；impl=只改 XDC 时跳过综合。",
    )
    parser.add_argument(
        "--to-step",
        default="write_bitstream",
        choices=("synth", "route_design", "write_bitstream"),
        help="流程终点（默认 write_bitstream）。",
    )
    parser.add_argument("--export-xsa", action="store_true", help="实现后导出 XSA。")
    parser.add_argument("--jobs", type=int, default=None, help="launch_runs -jobs（默认 ≤ 8）。")
    parser.add_argument(
        "--incremental",
        default="keep",
        help=(
            "增量参考 DCP：keep=保持原设置；auto=缓存快照并复用最新 routed DCP；"
            "off=关闭增量；或指定 .dcp 路径。"
        ),
    )
    parser.add_argument(
        "--route-mode",
        default="safe",
        choices=XPR_ROUTE_MODES,
        help=(
            "布线模式：safe=尊重工程原钩子；"
            "fast_fallback=多线程试跑且遇 0xC0000374 自动单线程断点续跑；"
            "fast_bit_first=先写 .bit 后写 .dcp。"
        ),
    )
    parser.add_argument(
        "--route-threads",
        type=int,
        default=4,
        help="fast_fallback / fast_bit_first 试跑布线线程数（1..8，默认 4）。",
    )
    parser.add_argument(
        "--host",
        help=(
            "执行主机：远程 Linux 主机别名（来自 remote-hosts.local.json）、"
            "auto（使用 default_host）或 local（强制本机）。"
        ),
    )
    parser.add_argument(
        "--remote-ref",
        default=None,
        help="配合 --host 使用：增量参考远端句柄（或 auto 自动复用同工程最近成功构建）。",
    )
    parser.add_argument(
        "--print-tcl",
        action="store_true",
        help="只打印 --flow 生成的 Tcl，不启动 Vivado。",
    )
    parser.add_argument("--workspace", help="Vivado 工作目录（默认 Tcl 所在目录或当前目录）。")
    parser.add_argument("--output-dir", help="日志与报告输出目录（默认自动创建在 jobs/<job_id>）。")
    parser.add_argument("--vivado-path", help="显式指定 Vivado 路径；默认按插件查找顺序。")
    parser.add_argument("--profile", help="工具链配置名（如复旦微套件 profile）。")
    parser.add_argument("--goal", default="", help="本次构建目标说明（显示在控制台任务卡）。")
    parser.add_argument(
        "--detach",
        action="store_true",
        help="启动注册后立即返回 JSON（含 job_id 与 watch_cmd），不等待构建结束。",
    )
    parser.add_argument(
        "--timeout",
        "--timeout-seconds",
        dest="timeout",
        default="auto",
        help="等待观察超时秒数，auto 按工程规模估算，范围 1..7200（默认 auto）。",
    )
    parser.add_argument(
        "--stall-seconds",
        default="auto",
        help="卡死阈值秒数，auto 按工程规模估算，0 关闭（默认 auto）。",
    )
    parser.add_argument("--poll-seconds", type=int, default=2, help="轮询间隔秒数（默认 2）。")
    parser.add_argument("--no-fail-fast", action="store_true", help="禁用 ^ERROR: 早错提前唤醒。")
    parser.add_argument("--no-mem-guard", action="store_true", help="禁用主机内存危急提前唤醒。")
    parser.add_argument("--quiet", action="store_true", help="关闭 stderr 进度条输出。")
    parser.add_argument(
        "--no-preflight",
        action="store_true",
        help="跳过写工程前的离线预检（errors 默认阻断启动）。",
    )
    parser.add_argument(
        "tclargs",
        nargs=argparse.REMAINDER,
        help="-- 之后的参数原样传给 Vivado -tclargs。",
    )
    return parser


async def run_batch_cli_async(
    args: argparse.Namespace,
    *,
    jobs_dir: Path | None = None,
) -> int:
    tclargs = list(getattr(args, "tclargs", None) or [])
    if tclargs[:1] == ["--"]:
        tclargs = tclargs[1:]

    try:
        stall_val = _parse_auto_or_int(
            getattr(args, "stall_seconds", "auto"), flag="--stall-seconds", allow_zero=True
        )
        timeout_val = _parse_auto_or_int(
            getattr(args, "timeout", "auto"), flag="--timeout", allow_zero=False
        )
        poll_val = max(1, int(getattr(args, "poll_seconds", 2)))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    tcl_file = getattr(args, "tcl", None)
    tcl_content: str | None = None
    heap_retry_tcl: str | None = None
    goal = getattr(args, "goal", "") or ""
    flow = getattr(args, "flow", None)
    raw_host = (getattr(args, "host", None) or "").strip()
    host_explicit = bool(raw_host and raw_host.lower() not in {"auto", "local"})
    if raw_host.lower() == "local":
        remote_host = ""
    elif host_explicit:
        remote_host = raw_host
    elif (
        flow
        and not getattr(args, "print_tcl", False)
        and not getattr(args, "vivado_path", None)
        and str(getattr(args, "flow_from", "auto")).lower() != "impl"
    ):
        remote_host = get_default_remote_host() or ""
    else:
        remote_host = ""
    try:
        if bool(flow) == bool(tcl_file):
            raise ValueError("必须且只能指定 --tcl 或 --flow 之一")
        if remote_host:
            try:
                if tcl_file:
                    res = submit_remote_tcl_build(
                        remote_host,
                        tcl_file=tcl_file,
                        workspace=getattr(args, "workspace", None),
                        tool_profile=getattr(args, "profile", None),
                        arguments=tclargs,
                        jobs=getattr(args, "jobs", None),
                        goal=goal,
                    )
                elif flow and getattr(args, "xpr", None):
                    rem_ref = getattr(args, "remote_ref", None)
                    if rem_ref is None and str(getattr(args, "incremental", "keep")).lower() == "auto":
                        rem_ref = "auto"
                    res = submit_remote_xpr_build(
                        remote_host,
                        args.xpr,
                        workspace=getattr(args, "workspace", None),
                        target=getattr(args, "to_step", "write_bitstream"),
                        reference=rem_ref,
                        jobs=getattr(args, "jobs", None),
                        tool_profile=getattr(args, "profile", None),
                        goal=goal,
                        skip_preflight=bool(getattr(args, "no_preflight", False)),
                    )
                else:
                    raise ValueError("--host 需配合 --flow xpr_build --xpr 或 --tcl 使用")
                if res.get("handle"):
                    port = preferred_console_port()
                    res["console_url"] = f"http://127.0.0.1:{port}/?job=remote:{res['handle']}"
                print(json.dumps(res, ensure_ascii=False, separators=(",", ":")))
                return 0 if res.get("ok") else 1
            except (RemoteCliError, OSError) as rem_exc:
                if host_explicit:
                    raise
                if not getattr(args, "quiet", False):
                    print(
                        f"[remote-fallback] 默认远端 {remote_host} 不可用或不兼容，"
                        f"已自动回退本机: {rem_exc}",
                        file=sys.stderr,
                    )
        if flow:
            if not getattr(args, "xpr", None):
                raise ValueError("--flow xpr_build 需要 --xpr")
            inc_mode = str(getattr(args, "incremental", "keep") or "keep")
            rt_mode = str(getattr(args, "route_mode", "safe") or "safe")
            rt_threads = int(getattr(args, "route_threads", 4) or 4)
            tcl_content = build_xpr_build_tcl(
                args.xpr,
                start=getattr(args, "flow_from", "auto"),
                to_step=getattr(args, "to_step", "write_bitstream"),
                export_xsa=bool(getattr(args, "export_xsa", False)),
                jobs=getattr(args, "jobs", None),
                incremental=inc_mode,
                route_mode=rt_mode,
                route_threads=rt_threads,
            )
            if (
                rt_mode == "fast_bit_first"
                and getattr(args, "to_step", "write_bitstream") != "synth"
            ):
                heap_retry_tcl = build_fast_bit_first_resume_tcl(
                    args.xpr,
                    to_step=getattr(args, "to_step", "write_bitstream"),
                    export_xsa=bool(getattr(args, "export_xsa", False)),
                )
            if getattr(args, "print_tcl", False):
                print(tcl_content)
                return 0
            goal = goal or f"xpr_build from={args.flow_from} to={args.to_step}"
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    preflight_res = None
    if not getattr(args, "no_preflight", False):
        target = preflight_target(
            xpr_build=(
                {"xpr": args.xpr, "from": getattr(args, "flow_from", "auto")} if flow else None
            ),
            tcl_file=tcl_file,
            cwd=getattr(args, "workspace", None),
            tcl_args=tclargs,
        )
        if target:
            preflight_res = run_preflight(target[0], start=target[1])
            if preflight_res.get("errors"):
                print(
                    json.dumps(
                        blocked_payload(preflight_res, cli=True),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )
                return 1
    pf_brief = warnings_brief(preflight_res) if preflight_res else None
    if pf_brief and not getattr(args, "quiet", False):
        print(f"[preflight] {json.dumps(pf_brief, ensure_ascii=False)}", file=sys.stderr)

    registry = BatchJobRegistry(jobs_dir=jobs_dir)
    try:
        job = await registry.start_batch_tcl(
            tcl_file=tcl_file,
            tcl_content=tcl_content,
            cwd=getattr(args, "workspace", None),
            output_dir=getattr(args, "output_dir", None),
            vivado_path=getattr(args, "vivado_path", None),
            profile=getattr(args, "profile", None),
            tcl_args=tclargs,
            goal=goal,
            heap_crash_retry_tcl=heap_retry_tcl,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    port = preferred_console_port()
    console_url = f"http://127.0.0.1:{port}/?job={job.job_id}"
    py_exe = sys.executable
    py_q = f'"{py_exe}"' if " " in py_exe else py_exe
    watch_cmd = f"{py_q} -B -m vivado_mcp watch --job {job.job_id}"

    launch_info = {
        "job_id": job.job_id,
        "status": job.status,
        "pid": job.pid,
        "log_path": job.log_path,
        "output_dir": job.output_dir,
        "console_url": console_url,
        "watch_cmd": watch_cmd,
    }
    if pf_brief:
        launch_info["preflight"] = pf_brief

    if job.status != "running":
        done_info = job.to_dict()
        if pf_brief:
            done_info["preflight"] = pf_brief
        print(json.dumps(done_info, ensure_ascii=False, separators=(",", ":")))
        return 0 if job.status == "completed" else 2

    if bool(getattr(args, "detach", False)):
        # Detach cleanly WITHOUT calling registry.close() (which terminates children).
        # Because stdout/stderr are file-backed and Vivado runs in its own process group,
        # the child build continues safely after this CLI exits.
        print(json.dumps(launch_info, ensure_ascii=False, separators=(",", ":")))
        return 0

    quiet = bool(getattr(args, "quiet", False))
    is_tty = bool(getattr(sys.stderr, "isatty", lambda: False)())
    if not quiet:
        print(
            f"[Vivado] 已启动 {job.job_id} (PID {job.pid}) | 控制台 {console_url}",
            file=sys.stderr,
            flush=True,
        )

    progress_lines_emitted = 0
    last_sig = ""
    last_emit_ts = 0.0
    last_tty_len = 0

    def _write_stderr(text: str, *, overwrite: bool = False) -> None:
        nonlocal last_tty_len
        if overwrite:
            pad = max(0, last_tty_len - len(text))
            payload = f"\r{text}{' ' * pad}"
            end = ""
            last_tty_len = len(text)
        else:
            prefix_cr = "\r" if (is_tty and last_tty_len > 0) else ""
            pad = max(0, last_tty_len - len(text)) if prefix_cr else 0
            payload = f"{prefix_cr}{text}{' ' * pad}"
            end = "\n"
            last_tty_len = 0
        try:
            print(payload, end=end, file=sys.stderr, flush=True)
        except UnicodeEncodeError:
            print(
                payload.encode("ascii", errors="replace").decode("ascii"),
                end=end,
                file=sys.stderr,
                flush=True,
            )

    def _on_progress(pct: float | None, msg: str) -> None:
        nonlocal progress_lines_emitted, last_sig, last_emit_ts, last_tty_len
        if quiet:
            return
        now = time.monotonic()
        sig = _progress_change_signature(pct, msg)
        changed = (progress_lines_emitted == 0) or (sig != last_sig)
        if not changed and not is_tty and (now - last_emit_ts) < _NON_TTY_HEARTBEAT_SEC:
            return
        line = format_terminal_progress_bar(pct, msg, prefix="Vivado")
        if is_tty:
            if progress_lines_emitted > 0 and changed and last_tty_len > 0:
                print("", file=sys.stderr, flush=True)
                last_tty_len = 0
            _write_stderr(line, overwrite=True)
        else:
            _write_stderr(line, overwrite=False)
        progress_lines_emitted += 1
        last_sig = sig
        last_emit_ts = now

    # Run watch_target_async cooperatively on THIS event loop so _watch_job runs freely!
    result = await watch_target_async(
        job_id=job.job_id,
        stall_seconds=stall_val,
        timeout_seconds=timeout_val,
        poll_seconds=poll_val,
        fail_fast=not bool(getattr(args, "no_fail_fast", False)),
        mem_guard=not bool(getattr(args, "no_mem_guard", False)),
        on_progress=None if quiet else _on_progress,
        jobs_dir=registry.jobs_dir,
    )

    # Give the in-process _watch_job task a brief moment to finish report parsing & JSON persist
    watch_task = registry._tasks.get(job.job_id)
    if watch_task is not None and not watch_task.done() and result.event in {
        "completed",
        "failed",
        "silent_exit",
    }:
        try:
            await asyncio.wait_for(asyncio.shield(watch_task), timeout=10.0)
        except (asyncio.TimeoutError, Exception):
            pass

    final_job = registry.get_job(job.job_id)
    final_elapsed = (
        final_job.elapsed_sec
        if (final_job is not None and final_job.elapsed_sec is not None)
        else result.elapsed_sec
    )
    if not quiet and progress_lines_emitted > 0:
        el_s = int(round(final_elapsed))
        el_fmt = f"{el_s // 60}m{el_s % 60:02d}s" if el_s >= 60 else f"{el_s}s"
        if result.exit_code == 0:
            wns_val = (
                (result.summary or {}).get("wns") if isinstance(result.summary, dict) else None
            )
            wns_txt = f" | WNS {wns_val:+.3f}ns" if isinstance(wns_val, (int, float)) else ""
            _write_stderr(
                format_terminal_progress_bar(100.0, f"已完成{wns_txt} | 总用时 {el_fmt}"),
                overwrite=False,
            )
        else:
            _write_stderr(
                f"[Vivado ! {result.event.upper()}] "
                f"{result.phase or result.hint or '异常退出'} | 已用 {el_fmt}",
                overwrite=False,
            )

    payload = result.to_compact_dict()
    if final_job is not None:
        payload["job_status"] = final_job.status
        payload["job_elapsed_sec"] = final_job.elapsed_sec
        payload["console_url"] = console_url
    if pf_brief:
        payload["preflight"] = pf_brief
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return int(result.exit_code)


def run_batch_main(argv: Sequence[str] | None = None, *, jobs_dir: Path | None = None) -> int:
    parser = _RunBatchArgumentParser(
        prog="vivado-mcp run-batch",
        description=(
            "启动已注册到控制台的 Vivado 批处理任务（文件化 stdio 防管道死锁，支持 --detach）。"
        ),
    )
    add_run_batch_arguments(parser)
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return asyncio.run(run_batch_cli_async(args, jobs_dir=jobs_dir))
    except KeyboardInterrupt:
        return 1

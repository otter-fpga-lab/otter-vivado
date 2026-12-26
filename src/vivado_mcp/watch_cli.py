"""零 Token 后台只读观察 CLI 子命令（`vivado-mcp watch`）。

退出码契约：
  0  completed / reached
  1  参数无效或目标不存在
  2  failed / silent_exit / early_error
  3  stalled（确认卡死，未杀 Vivado）
  4  timeout（健康运行达到观察上限，未杀 Vivado）
  5  memory_critical（主机内存危急，未杀 Vivado）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Sequence

from vivado_mcp.vivado.tcl_utils import validate_identifier
from vivado_mcp.watch_engine import WATCH_UNTIL_CHOICES, watch_target_async

_NON_TTY_HEARTBEAT_SEC = 60.0
_RE_VOLATILE_HB_PART = re.compile(
    r"^(?:已用\s+\d+(?:m\d+s|s)|RAM\s+\d+(?:\.\d+)?%)$"
)


class _WatchArgumentParser(argparse.ArgumentParser):
    """确保参数错误以退出码 1 退出，避免与失败退出码 2 冲突。"""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)


def add_watch_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """为 `watch` 子命令注册全部 CLI 参数。"""
    target_grp = parser.add_mutually_exclusive_group(required=False)
    target_grp.add_argument("--job", "--job-id", dest="job", help="批处理 / OOC 任务 job_id。")
    target_grp.add_argument("--run-dir", help=".runs/<run_name> 运行目录路径。")
    target_grp.add_argument("--xpr", help="Vivado .xpr 工程文件路径。")
    target_grp.add_argument(
        "--remote",
        dest="remote_handle",
        help="远端 Linux 构建 handle（host/ws/proj/id）。",
    )

    parser.add_argument(
        "--run", "--run-name", dest="run", default="impl_1",
        help="配合 --xpr 使用的 run 名（默认 impl_1）。",
    )
    parser.add_argument(
        "--until",
        default="complete",
        choices=WATCH_UNTIL_CHOICES,
        help="等待到达的目标步骤或 complete（默认 complete）。",
    )
    parser.add_argument(
        "--stall-seconds",
        "--stall",
        dest="stall_seconds",
        default="auto",
        help="卡死阈值秒数，auto 按工程规模估算，0 关闭（默认 auto）。",
    )
    parser.add_argument(
        "--timeout",
        "--timeout-seconds",
        dest="timeout",
        default="auto",
        help=(
            "观察超时秒数（别名 --timeout-seconds），auto 按工程规模估算且健康运行时"
            "自动续挂至 7200s，显式数值不续挂（默认 auto）。"
        ),
    )
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=2,
        help="轮询间隔秒数，范围 1..60（默认 2）。",
    )
    parser.add_argument(
        "--no-fail-fast",
        action="store_true",
        help="禁用日志 ^ERROR: [ 早错提前唤醒。",
    )
    parser.add_argument(
        "--no-mem-guard",
        action="store_true",
        help="禁用主机内存危急提前唤醒。",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出单行紧凑 JSON（<700 B，默认行为）。",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="输出人类可读多行摘要。",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="关闭终端 stderr 实时进度条，仅输出最终结果。",
    )
    return parser


def format_terminal_progress_bar(
    pct: float | None,
    message: str,
    *,
    prefix: str = "Vivado",
    width: int = 12,
    encoding: str | None = None,
) -> str:
    """构造单行终端进度条（自动按终端编码选择 Unicode/ASCII 块，不抛编码异常）。"""
    enc = (encoding if encoding is not None else getattr(sys.stderr, "encoding", "") or "").lower()
    use_unicode = "utf" in enc
    fill_ch = "█" if use_unicode else "#"
    empty_ch = "░" if use_unicode else "-"
    if isinstance(pct, (int, float)):
        clamped = max(0.0, min(100.0, float(pct)))
        filled = int(round(width * clamped / 100.0))
        bar = (fill_ch * filled) + (empty_ch * (width - filled))
        pct_str = f"{int(round(clamped)):3d}%"
    else:
        bar = (fill_ch * 3) + (empty_ch * max(0, width - 3))
        pct_str = " ... "
    return f"[{prefix} {bar} {pct_str}] {message}"


def _progress_change_signature(pct: float | None, msg: str) -> str:
    """Return stable phase/metric signature ignoring volatile elapsed/RAM counters."""
    pct_tok = str(int(round(pct))) if isinstance(pct, (int, float)) else "-"
    stable_parts = [
        p.strip()
        for p in str(msg or "").split("|")
        if p.strip() and not _RE_VOLATILE_HB_PART.match(p.strip())
    ]
    return f"{pct_tok}|{'|'.join(stable_parts)}"


def _parse_auto_or_int(raw: str, *, flag: str, allow_zero: bool) -> int | str:
    text = str(raw).strip().lower()
    if text == "auto":
        return "auto"
    try:
        val = int(text)
    except ValueError as exc:
        raise ValueError(f"{flag} 必须是 auto 或整数（收到 {raw!r}）") from exc
    if val < 0 or (not allow_zero and val == 0):
        limit = ">= 0" if allow_zero else ">= 1"
        raise ValueError(f"{flag} 必须 {limit}（收到 {val}）")
    return val


async def _watch_remote_handle(
    handle: str,
    *,
    poll_seconds: int,
    timeout_seconds: int | str | None,
    quiet: bool,
    pretty: bool,
) -> int:
    """轮询远端构建状态直到终态或超时（退出码 0/1/2/4）。"""
    from vivado_mcp.remote_bridge import refresh_remote_build
    from vivado_mcp.remote_build.core import CliError, parse_handle

    try:
        parse_handle(handle)
    except CliError as exc:
        err = {"error": str(exc)}
        print(f"[ERROR] {exc}" if pretty else json.dumps(err, ensure_ascii=False), file=sys.stderr)
        return 1

    eff_poll = max(5, poll_seconds) if poll_seconds else 10
    if timeout_seconds is None or str(timeout_seconds).strip().lower() == "auto":
        eff_timeout = 7200
    else:
        try:
            eff_timeout = int(timeout_seconds)
        except (TypeError, ValueError) as exc:
            err = {"error": f"--timeout 必须是 auto 或正整数（收到 {timeout_seconds!r}）"}
            print(
                f"[ERROR] {err['error']}" if pretty else json.dumps(err, ensure_ascii=False),
                file=sys.stderr,
            )
            return 1
        if eff_timeout <= 0:
            err = {"error": f"--timeout 必须 >= 1（收到 {eff_timeout}）"}
            print(
                f"[ERROR] {err['error']}" if pretty else json.dumps(err, ensure_ascii=False),
                file=sys.stderr,
            )
            return 1
    deadline = time.monotonic() + eff_timeout
    last_sig = ""
    last_emit = 0.0
    is_tty = bool(getattr(sys.stderr, "isatty", lambda: False)())
    while True:
        try:
            snap = await asyncio.to_thread(
                refresh_remote_build, handle, include_logs=True, tail_lines=20
            )
        except Exception as exc:
            err = {"error": str(exc), "handle": handle}
            msg = f"[ERROR] {exc}" if pretty else json.dumps(err, ensure_ascii=False)
            print(msg, file=sys.stderr)
            return 1

        state = str(snap.get("state") or "UNKNOWN").upper()
        phase = str(snap.get("current_phase") or "")
        elapsed = float(snap.get("elapsed_sec") or 0.0)
        el_s = int(round(elapsed))
        el_fmt = f"{el_s // 60}m{el_s % 60:02d}s" if el_s >= 60 else f"{el_s}s"
        sig = f"{state}|{phase}"
        now = time.monotonic()
        if not quiet and (sig != last_sig or (not is_tty and now - last_emit >= 60.0)):
            line = f"[Remote {state}] {phase or handle} | 已用 {el_fmt}"
            print(line, file=sys.stderr, flush=True)
            last_sig = sig
            last_emit = now

        if state == "SUCCEEDED":
            rc = 0
            break
        if state in {"FAILED", "STALE", "PACKAGING_FAILED", "CANCELLED"}:
            rc = 2
            break
        if time.monotonic() >= deadline:
            snap["state"] = "TIMEOUT"
            snap["status"] = "timeout"
            rc = 4
            break
        await asyncio.sleep(eff_poll)

    compact = {
        "handle": snap.get("handle", handle),
        "state": snap.get("state", "UNKNOWN"),
        "status": snap.get("status", "unknown"),
        "current_phase": snap.get("current_phase", ""),
        "elapsed_sec": snap.get("elapsed_sec", 0.0),
        "fetched_dir": snap.get("fetched_dir", ""),
        "exit_code": snap.get("exit_code"),
    }
    if pretty:
        print(
            f"handle: {compact['handle']}\n"
            f"state: {compact['state']} ({compact['status']})\n"
            f"phase: {compact['current_phase']}\n"
            f"elapsed_sec: {compact['elapsed_sec']}\n"
            f"exit_code: {compact['exit_code']}"
        )
    else:
        print(json.dumps(compact, ensure_ascii=False, separators=(",", ":")))
    return rc


async def run_watch_cli_async(
    args: argparse.Namespace,
    *,
    jobs_dir: Path | None = None,
) -> int:
    """执行 `vivado-mcp watch` 并返回精确退出码 0/1/2/3/4/5。"""
    has_job = bool(getattr(args, "job", None) and str(args.job).strip())
    has_rdir = bool(getattr(args, "run_dir", None) and str(args.run_dir).strip())
    has_xpr = bool(getattr(args, "xpr", None) and str(args.xpr).strip())
    has_remote = bool(getattr(args, "remote_handle", None) and str(args.remote_handle).strip())
    if int(has_job) + int(has_rdir) + int(has_xpr) + int(has_remote) != 1:
        err = {"error": "必须且只能指定 --job、--run-dir、--xpr 或 --remote 之一"}
        print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
        return 1
    if has_remote:
        try:
            timeout_val = _parse_auto_or_int(
                getattr(args, "timeout", "auto"), flag="--timeout", allow_zero=False
            )
            poll_val = int(getattr(args, "poll_seconds", 2))
            if poll_val < 0:
                raise ValueError(f"--poll-seconds 不能为负数（收到 {poll_val}）")
        except ValueError as exc:
            err = {"error": str(exc)}
            print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
            return 1
        return await _watch_remote_handle(
            str(args.remote_handle).strip(),
            poll_seconds=poll_val,
            timeout_seconds=timeout_val,
            quiet=bool(getattr(args, "quiet", False)),
            pretty=bool(getattr(args, "pretty", False)),
        )

    try:
        run_name = validate_identifier(getattr(args, "run", "impl_1") or "impl_1", "run")
        stall_val = _parse_auto_or_int(
            getattr(args, "stall_seconds", "auto"), flag="--stall-seconds", allow_zero=True
        )
        timeout_val = _parse_auto_or_int(
            getattr(args, "timeout", "auto"), flag="--timeout", allow_zero=False
        )
        poll_val = int(getattr(args, "poll_seconds", 2))
        if poll_val < 0:
            raise ValueError(f"--poll-seconds 不能为负数（收到 {poll_val}）")
        quiet = bool(getattr(args, "quiet", False))
        is_tty = bool(getattr(sys.stderr, "isatty", lambda: False)())
        progress_lines_emitted = 0
        last_sig = ""
        last_emit_ts = 0.0
        last_tty_len = 0

        def _write_stderr_line(text: str, *, overwrite: bool = False) -> None:
            nonlocal last_tty_len
            out_text = text
            if overwrite:
                pad = max(0, last_tty_len - len(out_text))
                end = ""
                prefix_cr = "\r"
                last_tty_len = len(out_text)
                payload = f"{prefix_cr}{out_text}{' ' * pad}"
            else:
                prefix_cr = "\r" if (is_tty and last_tty_len > 0) else ""
                pad = max(0, last_tty_len - len(out_text)) if prefix_cr else 0
                end = "\n"
                last_tty_len = 0
                payload = f"{prefix_cr}{out_text}{' ' * pad}"
            try:
                print(payload, end=end, file=sys.stderr, flush=True)
            except UnicodeEncodeError:
                ascii_payload = payload.encode("ascii", errors="replace").decode("ascii")
                print(ascii_payload, end=end, file=sys.stderr, flush=True)

        def _on_cli_progress(pct: float | None, msg: str) -> None:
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
                # Commit a newline when phase advances; overwrite in-place on heartbeats
                if progress_lines_emitted > 0 and changed and last_tty_len > 0:
                    print("", file=sys.stderr, flush=True)
                    last_tty_len = 0
                _write_stderr_line(line, overwrite=True)
            else:
                _write_stderr_line(line, overwrite=False)
            progress_lines_emitted += 1
            last_sig = sig
            last_emit_ts = now

        result = await watch_target_async(
            job_id=args.job if has_job else None,
            run_dir=args.run_dir if has_rdir else None,
            xpr_path=args.xpr if has_xpr else None,
            run_name=run_name,
            until=getattr(args, "until", "complete"),
            stall_seconds=stall_val,
            timeout_seconds=timeout_val,
            poll_seconds=poll_val,
            fail_fast=not bool(getattr(args, "no_fail_fast", False)),
            mem_guard=not bool(getattr(args, "no_mem_guard", False)),
            on_progress=None if quiet else _on_cli_progress,
            jobs_dir=jobs_dir,
        )
        if not quiet and progress_lines_emitted > 0:
            el_s = int(round(result.elapsed_sec))
            el_fmt = f"{el_s // 60}m{el_s % 60:02d}s" if el_s >= 60 else f"{el_s}s"
            if result.exit_code == 0:
                wns_val = (
                    (result.summary or {}).get("wns")
                    if isinstance(result.summary, dict)
                    else None
                )
                wns_txt = f" | WNS {wns_val:+.3f}ns" if isinstance(wns_val, (int, float)) else ""
                final_line = format_terminal_progress_bar(
                    100.0, f"已完成{wns_txt} | 观察耗时 {el_fmt}", prefix="Vivado"
                )
            else:
                final_line = (
                    f"[Vivado ! {result.event.upper()}] "
                    f"{result.phase or result.hint or '异常退出'} | 观察耗时 {el_fmt}"
                )
            _write_stderr_line(final_line, overwrite=False)
    except (ValueError, FileNotFoundError, OSError) as exc:
        if getattr(args, "pretty", False):
            print(f"[ERROR] {exc}", file=sys.stderr)
        else:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    if getattr(args, "pretty", False):
        print(result.format_human())
    else:
        print(
            json.dumps(
                result.to_compact_dict(),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
    return int(result.exit_code)


def run_watch_cli(args: argparse.Namespace, *, jobs_dir: Path | None = None) -> int:
    """`run_watch_cli_async` 的同步入口。"""
    return asyncio.run(run_watch_cli_async(args, jobs_dir=jobs_dir))


def watch_main(argv: Sequence[str] | None = None, *, jobs_dir: Path | None = None) -> int:
    """独立解析并运行 `vivado-mcp watch` 参数。"""
    parser = _WatchArgumentParser(
        prog="vivado-mcp watch",
        description="零 Token 后台只读观察 Vivado 运行或批处理任务（退出码 0/2/3/4/5）。",
    )
    add_watch_arguments(parser)
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return run_watch_cli(args, jobs_dir=jobs_dir)
    except KeyboardInterrupt:
        return 1

"""独立启动本地 Vivado 控制台 HTTP 页面（零 Vivado 进程开销）。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from urllib.parse import urlsplit

from vivado_mcp.console_http import (
    ENV_STANDALONE_CONSOLE,
    ConsoleHttpServer,
    clear_inherited_proxy_env,
    open_console_app_window,
    preferred_console_port,
    probe_existing_console_hub,
    spawn_standalone_console_hub,
)
from vivado_mcp.mcp_proxy import (
    _DEFAULT_WATCH_ROOT,
    _PROCESS_START_FP,
    ENV_AUTO_RELOAD,
    compute_source_fingerprint,
)
from vivado_mcp.server import AppContext, compute_worker_busy_state
from vivado_mcp.vivado.session_manager import SessionManager


async def _standalone_auto_reload_loop(
    app_ctx: AppContext,
    server: ConsoleHttpServer,
    port: int,
    *,
    poll_sec: float = 2.0,
    debounce_sec: float = 1.2,
) -> None:
    """独立常驻控制台后台热更新监视器：源码变动稳定且当前空闲时无感自重启。"""
    if port <= 0 or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if os.environ.get(ENV_AUTO_RELOAD, "1").strip().lower() in {"0", "false", "no", "off"}:
        return
    pending_fp: tuple[int, int] | None = None
    pending_since = 0.0
    while True:
        await asyncio.sleep(poll_sec)
        cur_fp = await asyncio.to_thread(compute_source_fingerprint, _DEFAULT_WATCH_ROOT)
        if cur_fp == (0, 0) or cur_fp == _PROCESS_START_FP:
            pending_fp = None
            continue
        now = time.monotonic()
        if cur_fp != pending_fp:
            pending_fp = cur_fp
            pending_since = now
            continue
        if (now - pending_since) < debounce_sec:
            continue
        busy, _ = compute_worker_busy_state(app_ctx)
        if busy:
            continue
        spawned = await asyncio.to_thread(
            spawn_standalone_console_hub, port, wait_port=True, wait_ready_sec=0.0
        )
        if spawned:
            with contextlib.suppress(Exception):
                server.close()
            os._exit(0)


async def run_console_cli(args) -> None:
    """在回环地址启动独立常驻 Vivado 控制台页面（支持单实例复用、后台脱离与平滑重启）。"""
    raw_port = getattr(args, "port", None)
    requested_port = preferred_console_port() if raw_port is None else raw_port
    if type(requested_port) is not int or not (0 <= requested_port <= 65535):
        raise ValueError("--port 必须在 0~65535 之间")

    inspect_arg = getattr(args, "inspect", None)
    wait_port = bool(getattr(args, "wait_port", False))
    daemon_mode = bool(getattr(args, "daemon", False))
    no_browser = bool(getattr(args, "no_browser", False))
    prefer_browser = bool(getattr(args, "browser", False))

    if requested_port > 0 and not inspect_arg and not wait_port:
        existing_url = await asyncio.to_thread(probe_existing_console_hub, requested_port)
        if existing_url:
            print(f"[INFO] 复用已运行的 otter-vivado 控制台: {existing_url}", file=sys.stderr)
            print(existing_url, flush=True)
            if not no_browser:
                await asyncio.to_thread(
                    open_console_app_window,
                    existing_url,
                    prefer_browser=prefer_browser,
                )
            return

    if daemon_mode and requested_port > 0 and not inspect_arg:
        url = await asyncio.to_thread(
            spawn_standalone_console_hub,
            requested_port,
            wait_port=wait_port,
            wait_ready_sec=6.0,
        )
        if url:
            print(url, flush=True)
            if not no_browser:
                await asyncio.to_thread(
                    open_console_app_window,
                    url,
                    prefer_browser=prefer_browser,
                )
            return
        raise RuntimeError(f"未能拉起独立控制台服务（端口 {requested_port}）。")

    os.environ[ENV_STANDALONE_CONSOLE] = "1"
    clear_inherited_proxy_env(os.environ)
    app_ctx = AppContext(session_manager=SessionManager(vivado_path=""))
    inspected_path: str | None = None
    if inspect_arg:
        entry = await asyncio.to_thread(
            app_ctx.batch_jobs.inspect_and_remember, inspect_arg
        )
        inspected_path = entry["target_path"]

    bind_port = requested_port
    if requested_port > 0 and inspect_arg:
        existing_url = await asyncio.to_thread(probe_existing_console_hub, requested_port)
        if existing_url:
            print(
                f"[INFO] 端口 {requested_port} 已有共享控制台运行，--inspect 将回退到自动端口。",
                file=sys.stderr,
            )
            bind_port = 0

    server = ConsoleHttpServer(
        app_ctx, loop=asyncio.get_running_loop(), port=bind_port
    )
    app_ctx.console_http = server
    reload_task: asyncio.Task[None] | None = None
    try:
        url = ""
        if wait_port and bind_port > 0:
            deadline = time.monotonic() + 6.0
            last_exc: OSError | None = None
            while time.monotonic() < deadline:
                try:
                    url = await asyncio.to_thread(server.start)
                    last_exc = None
                    break
                except OSError as exc:
                    last_exc = exc
                    await asyncio.sleep(0.2)
            if not url and last_exc is not None:
                raise last_exc
        if not url:
            try:
                url = await asyncio.to_thread(server.start)
            except OSError as exc:
                if bind_port == 0:
                    raise
                print(
                    f"[WARN] 首选端口 {bind_port} 已被占用 ({exc})，回退到自动分配端口。",
                    file=sys.stderr,
                )
                server = ConsoleHttpServer(app_ctx, loop=asyncio.get_running_loop(), port=0)
                app_ctx.console_http = server
                url = await asyncio.to_thread(server.start)
        if inspected_path:
            server.set_selection(inspected_path=inspected_path)
        actual_port = urlsplit(url).port or 0
        if actual_port > 0 and bind_port > 0:
            reload_task = asyncio.create_task(
                _standalone_auto_reload_loop(app_ctx, server, actual_port)
            )
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            async def _prewarm_state() -> None:
                from vivado_mcp.tools.console_app_tools import collect_console_state

                with contextlib.suppress(Exception):
                    await collect_console_state(app_ctx)

            asyncio.create_task(_prewarm_state())
        print(url, flush=True)
        if not no_browser:
            await asyncio.to_thread(
                open_console_app_window,
                url,
                prefer_browser=prefer_browser,
            )
        await asyncio.Event().wait()
    finally:
        if reload_task is not None:
            reload_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reload_task
        await asyncio.to_thread(server.close)
        await app_ctx.batch_jobs.close()
        app_ctx.shared_registry.close()

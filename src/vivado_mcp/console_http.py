"""向本机浏览器（Codex / Claude Code / CLI 等非 MCP App 宿主）提供 Vivado 控制台 HTTP 服务。"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files as pkg_files
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from vivado_mcp.unified_bridge import (
    DEFAULT_BOARD_PORT,
    browse_local_directory,
    browse_local_file,
    delete_deployment_target,
    delta_sync_bundle_to_target,
    ensure_local_vitis_console,
    get_target,
    launch_otter_board,
    list_deployment_targets,
    list_pinned_bundles,
    pin_bundle_dir,
    proxy_vitis_request,
    resolve_dropped_path,
    set_active_target,
    unpin_bundle_dir,
    upsert_deployment_target,
)

if TYPE_CHECKING:
    from vivado_mcp.server import AppContext

DEFAULT_CONSOLE_PORT = 18765
_CONSOLE_APP_ID = "otter-vivado-console"
ENV_STANDALONE_CONSOLE = "OTTER_STANDALONE_CONSOLE"
ENV_CONSOLE_APP_WINDOW = "OTTER_CONSOLE_APP_WINDOW"
ENV_CONSOLE_BROWSER = "OTTER_CONSOLE_BROWSER"
_INHERITED_PROXY_ENV_KEYS = (
    "OTTER_MCP_PROXY_PID",
    "OTTER_MCP_PROXY_STATE_FILE",
    "OTTER_MCP_PROXY_RELOAD_FILE",
    "OTTER_MCP_WATCH_ROOT",
    "OTTER_MCP_LOADED_FP",
    "OTTER_MCP_WORKER_GEN",
    "OTTER_RESTORE_CONSOLE_PORT",
)


def clear_inherited_proxy_env(env: dict[str, str] | Any) -> None:
    """移除从 MCP 代理 worker 继承的指纹与 IPC 环境变量，避免独立控制台误判代码过期。"""
    for key in _INHERITED_PROXY_ENV_KEYS:
        env.pop(key, None)


_MAX_BODY = 64 * 1024
_ALLOWED_ACTIONS = frozenset(
    {
        "inspect_path",
        "remove_inspected",
        "read_report",
        "read_hier_utilization",
        "extract_hier_utilization",
        "open_folder",
        "cancel_job",
        "clear_finished",
        "ensure_local_web",
        "open_local_browser",
        "open_companion_console",
        "kill_process",
        "kill_all_orphans",
        "cleanup_stale_registry",
        "reload_backend",
        "remote_probe",
        "remote_submit",
        "remote_refresh",
        "remote_fetch",
        "remote_logs",
    }
)
_ALLOWED_KEYS = frozenset(
    {
        "action",
        "path",
        "job_id",
        "report_path",
        "max_lines",
        "pid",
        "force",
        "host",
        "handle",
        "target",
        "reference",
        "jobs",
        "goal",
    }
)


def _app_window_profile_dir(profile_name: str) -> Path:
    """为独立无顶栏控制台窗口分配隔离的 Chromium 配置文件目录，保持独立任务栏图标与窗口记忆。"""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", profile_name.strip()) or "otter-vivado"
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / safe / "app_window"


def find_chromium_app_browser() -> str | None:
    """按平台查找支持 `--app=` 无顶栏独立窗口模式的 Chromium 系浏览器（Chrome / Edge）。"""
    override = os.environ.get(ENV_CONSOLE_BROWSER, "").strip().strip('"')
    if override and Path(override).is_file():
        return override

    candidates: list[str] = []
    if sys.platform == "win32":
        roots = [
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("PROGRAMFILES(X86)", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rel_bins = (
            ("Google", "Chrome", "Application", "chrome.exe"),
            ("Microsoft", "Edge", "Application", "msedge.exe"),
            ("Chromium", "Application", "chrome.exe"),
        )
        for rel in rel_bins:
            for root in roots:
                if root:
                    candidates.append(str(Path(root).joinpath(*rel)))
        for exe in ("chrome", "msedge"):
            found = shutil.which(exe)
            if found:
                candidates.append(found)
    elif sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
            ]
        )
    else:
        for exe in (
            "google-chrome",
            "google-chrome-stable",
            "microsoft-edge",
            "chromium",
            "chromium-browser",
        ):
            found = shutil.which(exe)
            if found:
                candidates.append(found)

    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    return None


def open_console_app_window(
    url: str,
    *,
    profile_name: str = "otter-vivado",
    width: int = 1440,
    height: int = 920,
    prefer_browser: bool = False,
    allow_in_tests: bool = False,
) -> bool:
    """以类桌面无地址栏独立窗口打开控制台；不支持或显式要求时回退到系统默认浏览器。"""
    target = str(url or "").strip()
    if not target:
        return False
    parsed = urlsplit(target)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError(f"仅允许打开本机回环地址，收到: {target!r}")

    env_disabled = os.environ.get(ENV_CONSOLE_APP_WINDOW, "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }
    if (
        prefer_browser
        or env_disabled
        or (not allow_in_tests and os.environ.get("PYTEST_CURRENT_TEST"))
    ):
        return bool(webbrowser.open(target))

    from vivado_mcp.desktop_window import is_desktop_shell_available, spawn_desktop_window

    if is_desktop_shell_available() and spawn_desktop_window(
        target, profile_name=profile_name, width=width, height=height
    ):
        return True

    browser_exe = find_chromium_app_browser()
    if not browser_exe:
        return bool(webbrowser.open(target))

    profile_dir = _app_window_profile_dir(profile_name)
    try:
        profile_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return bool(webbrowser.open(target))

    cmd = [
        browser_exe,
        f"--app={target}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={max(900, int(width))},{max(640, int(height))}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        "--force-dark-mode",
    ]
    kwargs: dict[str, Any] = {
        "cwd": tempfile.gettempdir(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
        return True
    except OSError:
        return bool(webbrowser.open(target))


def _read_web_asset(filename: str) -> bytes | None:
    """读取打包在 vivado_mcp/web 下的轻量静态图标资源。"""
    try:
        return pkg_files("vivado_mcp").joinpath("web", filename).read_bytes()
    except (FileNotFoundError, OSError, ModuleNotFoundError):
        return None


_WEB_APP_HEAD_TAGS = (
    '  <meta name="theme-color" content="#252527" />\n'
    '  <link rel="icon" type="image/png" sizes="256x256" href="/icon.png" />\n'
    '  <link rel="icon" href="/favicon.ico" sizes="any" />\n'
    '  <link rel="manifest" href="/manifest.webmanifest" />\n'
)


def _inject_web_app_head(html: str) -> str:
    """仅在本地 Web HTTP 响应中注入图标、manifest 与主题色（保持 MCP App 单文件零外链）。"""
    if 'rel="manifest"' in html:
        return html
    idx = html.find("</head>")
    if idx == -1:
        return html
    return f"{html[:idx]}{_WEB_APP_HEAD_TAGS}{html[idx:]}"


_WEB_APP_MANIFEST_BYTES = json.dumps(
    {
        "name": "Vivado 控制台 · Otter Vivado",
        "short_name": "Otter Vivado",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#1E1E20",
        "theme_color": "#252527",
        "icons": [
            {
                "src": "/icon.png",
                "sizes": "256x256",
                "type": "image/png",
                "purpose": "any",
            }
        ],
    },
    ensure_ascii=False,
).encode("utf-8")


def preferred_console_port() -> int:
    """返回首选控制台端口（默认 18765，可通过 OTTER_VIVADO_CONSOLE_PORT 覆盖）。"""
    raw = os.environ.get("OTTER_VIVADO_CONSOLE_PORT", "").strip()
    if raw:
        try:
            port = int(raw)
            if 0 <= port <= 65535:
                return port
        except ValueError:
            pass
    return DEFAULT_CONSOLE_PORT


def is_standalone_console_mode() -> bool:
    """返回当前进程是否以独立常驻控制台模式运行（脱离 AI 宿主生命周期）。"""
    return os.environ.get(ENV_STANDALONE_CONSOLE, "").strip().lower() in {"1", "true", "yes"}


def _preferred_background_python() -> str:
    """Windows 下优先选用同环境 pythonw.exe，避免后台常驻进程弹出黑窗。"""
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.name.lower() == "python.exe":
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            return str(pyw)
    return str(exe)


def spawn_standalone_console_hub(
    port: int,
    *,
    wait_port: bool = False,
    wait_ready_sec: float = 4.0,
) -> str | None:
    """以独立脱离进程方式拉起常驻本地控制台，并在就绪后返回 URL。"""
    if type(port) is not int or not (1 <= port <= 65535):
        return None
    py_exe = _preferred_background_python()
    cmd = [py_exe, "-B", "-m", "vivado_mcp", "console", "--no-browser", "--port", str(port)]
    if wait_port:
        cmd.append("--wait-port")
    from vivado_mcp.vivado.child_env import sanitize_vivado_child_env

    env = sanitize_vivado_child_env(os.environ)
    env[ENV_STANDALONE_CONSOLE] = "1"
    clear_inherited_proxy_env(env)
    kwargs: dict[str, Any] = {
        "cwd": tempfile.gettempdir(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
    except OSError:
        return None
    if wait_ready_sec <= 0:
        return f"http://127.0.0.1:{port}/"
    deadline = time.monotonic() + wait_ready_sec
    while time.monotonic() < deadline:
        url = probe_existing_console_hub(port, timeout=0.2)
        if url:
            return url
        time.sleep(0.15)
    return None


def probe_existing_console_hub(port: int, *, timeout: float = 0.25) -> str | None:
    """快速探测 127.0.0.1:<port>/api/health 是否已有 otter-vivado 控制台在运行。"""
    if type(port) is not int or port <= 0 or port > 65535:
        return None
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        body = resp.read(2048)
        data = json.loads(body.decode("utf-8"))
        if isinstance(data, dict) and data.get("app") == _CONSOLE_APP_ID:
            return f"http://127.0.0.1:{port}/"
    except (OSError, ValueError, UnicodeError, TimeoutError, http.client.HTTPException):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
    return None


def _etag_state_digest(state: dict[str, Any]) -> str:
    """生成忽略秒级时钟与微小 OS 内存抖动的弱 ETag，避免空闲轮询反复重绘 DOM。"""
    snap = dict(state)
    snap.pop("server_time", None)
    sys_obj = snap.get("system")
    if isinstance(sys_obj, dict):
        sys_clean = dict(sys_obj)
        mem = sys_clean.get("memory")
        if isinstance(mem, dict):
            sys_clean["memory"] = {
                "total_gb": round(float(mem.get("total_gb") or 0.0), 1),
                "used_bucket": int(float(mem.get("used_gb") or 0.0) * 2),
                "commit_bucket": int(float(mem.get("commit_used_gb") or 0.0) * 2),
                "level": mem.get("level"),
            }
        procs = sys_clean.get("eda_processes")
        if isinstance(procs, list):
            sys_clean["eda_processes"] = [
                {
                    "pid": p.get("pid"),
                    "name": p.get("name"),
                    "is_orphan": p.get("is_orphan"),
                    "external_active": p.get("external_active"),
                    "owner_client": p.get("owner_client"),
                    "rss_bucket": int(float(p.get("rss_mb") or 0.0) // 64),
                }
                for p in procs
                if isinstance(p, dict)
            ]
        snap["system"] = sys_clean
    raw = json.dumps(snap, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return f'W/"{hashlib.sha1(raw).hexdigest()[:16]}"'


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """拒绝重复 JSON 键，避免解析歧义。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


_STYLE_MARKER_RE = re.compile(r"(<!--\s*CONSOLE_STYLE\s*-->\s*)<style>")
_SCRIPT_MARKER_RE = re.compile(r"(<!--\s*CONSOLE_SCRIPT\s*-->\s*)<script>")


def _inject_csp_nonce(html: str, nonce: str) -> str:
    """为内联 <style> 与最外层 <script> 注入当前会话 CSP nonce。"""
    if _STYLE_MARKER_RE.search(html):
        out = _STYLE_MARKER_RE.sub(
            lambda m: f'{m.group(1)}<style nonce="{nonce}">', html, count=1
        )
    else:
        out = html.replace("<style>", f'<style nonce="{nonce}">', 1)

    if _SCRIPT_MARKER_RE.search(out):
        out = _SCRIPT_MARKER_RE.sub(
            lambda m: f'{m.group(1)}<script nonce="{nonce}">', out, count=1
        )
    else:
        # 兜底：从 </style> 之后找第一个 <script>（外层脚本包装标签），避免被 JS 字面量干扰
        style_end = out.find("</style>")
        search_from = style_end + len("</style>") if style_end != -1 else 0
        idx = out.find("<script>", search_from)
        if idx != -1:
            out = f'{out[:idx]}<script nonce="{nonce}">{out[idx + len("<script>"):]}'
    return out


def _validate_action_payload(payload: Any) -> dict[str, Any]:
    """严格校验 /api/action 请求体结构与字段类型。"""
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    extra = set(payload) - _ALLOWED_KEYS
    if extra:
        raise ValueError(f"包含不支持的参数字段: {', '.join(sorted(extra))}")
    action = payload.get("action")
    if not isinstance(action, str) or action.strip() not in _ALLOWED_ACTIONS:
        raise ValueError("无效的控制台操作")
    clean: dict[str, Any] = {"action": action.strip()}
    for str_key in (
        "path",
        "job_id",
        "report_path",
        "host",
        "handle",
        "target",
        "reference",
        "goal",
    ):
        val = payload.get(str_key)
        if val is not None:
            if not isinstance(val, str):
                raise ValueError(f"{str_key} 必须是字符串")
            clean[str_key] = val
    for int_key in ("max_lines", "pid", "jobs"):
        val = payload.get(int_key)
        if val is not None:
            if type(val) is not int or val < 1:
                raise ValueError(f"{int_key} 必须是正整数")
            clean[int_key] = val
    force = payload.get("force")
    if force is not None:
        if not isinstance(force, bool):
            raise ValueError("force 必须是布尔值")
        clean["force"] = force
    return clean


class _ConsoleServer(ThreadingHTTPServer):
    """慢速浏览器连接不得阻止服务退出，且不向 stderr 泄露敏感信息。"""

    daemon_threads = True
    block_on_close = False
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address

    def handle_error(self, request, client_address):
        pass


class ConsoleHttpServer:
    """仅绑定 127.0.0.1 的单页控制台本地 HTTP 服务。

    复用与 MCP App 相同的 ``console.html`` 与底层 ``AppContext`` 状态/动作逻辑，
    严格校验 ``Host`` / ``Origin`` / ``Sec-Fetch-Site``，无 CORS 放行。
    """

    def __init__(
        self,
        app_ctx: AppContext,
        loop: asyncio.AbstractEventLoop | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ):
        if host != "127.0.0.1":
            raise ValueError("ConsoleHttpServer 仅允许绑定回环地址 127.0.0.1")
        if type(port) is not int or not (0 <= port <= 65535):
            raise ValueError("port 必须在 0~65535 之间")
        self._app_ctx = app_ctx
        self._loop = loop
        self._host = host
        self._port = port
        self._server: _ConsoleServer | None = None
        self._thread: threading.Thread | None = None
        self._url = ""
        self._lock = threading.Lock()
        self._selection_seq = 0
        self._selected_job_id: str | None = None
        self._selected_inspected_path: str | None = None
        self._state_cache: tuple[float, bytes, bytes, str] | None = None
        self._state_refreshing = False
        self._html_cache: tuple[str, str] | None = None

    def invalidate_state_cache(self) -> None:
        with self._lock:
            self._state_cache = None

    @property
    def url(self) -> str:
        with self._lock:
            return self._url

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._server is not None and bool(self._url)

    @property
    def host_port(self) -> str:
        with self._lock:
            if not self._url:
                return ""
            return self._url.removeprefix("http://").rstrip("/")

    def set_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        with self._lock:
            self._loop = loop

    def set_selection(
        self,
        *,
        job_id: str | None = None,
        inspected_path: str | None = None,
    ) -> None:
        clean_job = job_id.strip() if isinstance(job_id, str) and job_id.strip() else None
        clean_insp = (
            inspected_path.strip()
            if isinstance(inspected_path, str) and inspected_path.strip()
            else None
        )
        if not clean_job and not clean_insp:
            return
        with self._lock:
            self._selection_seq += 1
            self._selected_job_id = clean_job
            self._selected_inspected_path = clean_insp
            self._state_cache = None

    def _run_coro(self, coro_fn: Callable[[], Any], *, timeout: float = 20.0) -> Any:
        with self._lock:
            loop = self._loop
        if loop is not None and loop.is_running():
            coro = coro_fn()
            try:
                future = asyncio.run_coroutine_threadsafe(coro, loop)
            except Exception:
                coro.close()
                raise
            return future.result(timeout=timeout)
        return asyncio.run(coro_fn())

    def start(self) -> str:
        """启动本地控制台 HTTP 服务；重复调用幂等返回同一 URL。"""
        from vivado_mcp.tools.console_app_tools import (
            collect_console_state,
            execute_console_action,
            read_console_html,
        )

        with self._lock:
            if self._server is not None:
                return self._url

            base_csp = (
                "default-src 'none'; "
                "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
                "form-action 'none'; object-src 'none'"
            )
            parent = self
            app_ctx = self._app_ctx

            class Handler(BaseHTTPRequestHandler):
                """仅开放 `/`、`/api/health`、`/api/state` 与 `/api/action` 四个精确路由。"""

                def log_message(self, format, *args):
                    pass

                def version_string(self):
                    return "OtterVivadoConsole"

                def _respond(
                    self,
                    status: int,
                    body: bytes,
                    content_type: str = "text/plain; charset=utf-8",
                    *,
                    csp_header: str = base_csp,
                    extra_headers: dict[str, str] | None = None,
                    allow_gzip: bool = False,
                    precompressed_gzip: bytes | None = None,
                ) -> None:
                    try:
                        self.send_response(status)
                        send_body = body
                        content_encoding = ""
                        if (
                            status not in {204, 304}
                            and (allow_gzip or precompressed_gzip is not None)
                            and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
                        ):
                            if precompressed_gzip is not None:
                                send_body = precompressed_gzip
                                content_encoding = "gzip"
                            elif len(body) >= 1024:
                                send_body = gzip.compress(body, compresslevel=4)
                                content_encoding = "gzip"
                        headers_map = {
                            "Cache-Control": "no-store",
                            "Content-Security-Policy": csp_header,
                            "Referrer-Policy": "no-referrer",
                            "X-Content-Type-Options": "nosniff",
                            "X-Frame-Options": "DENY",
                            "Cross-Origin-Resource-Policy": "same-origin",
                            "Connection": "close",
                        }
                        if extra_headers:
                            headers_map.update(extra_headers)
                        if content_encoding:
                            headers_map["Content-Encoding"] = content_encoding
                            headers_map["Vary"] = "Accept-Encoding"
                        if status not in {204, 304}:
                            headers_map["Content-Type"] = content_type
                            headers_map["Content-Length"] = str(len(send_body))
                        for key, value in headers_map.items():
                            self.send_header(key, value)
                        self.end_headers()
                        if status not in {204, 304} and self.command != "HEAD":
                            self.wfile.write(send_body)
                    except (BrokenPipeError, ConnectionResetError, TimeoutError):
                        pass
                    self.close_connection = True

                def _json(self, status: int, value: Any) -> None:
                    body = json.dumps(
                        value, ensure_ascii=False, allow_nan=False
                    ).encode("utf-8")
                    self._respond(
                        status,
                        body,
                        "application/json; charset=utf-8",
                        allow_gzip=True,
                    )

                def send_error(self, code, message=None, explain=None):
                    self._respond(code, b"Request rejected")

                def _allowed_source(self, *, write: bool = False) -> bool:
                    host = f"127.0.0.1:{self.server.server_address[1]}"
                    hosts = self.headers.get_all("Host", [])
                    origins = self.headers.get_all("Origin", [])
                    sec_fetch = self.headers.get_all("Sec-Fetch-Site", [])
                    origin_ok = (
                        origins == [f"http://{host}"]
                        if write
                        else (not origins or origins == [f"http://{host}"])
                    )
                    return (
                        hosts == [host]
                        and origin_ok
                        and sec_fetch in ([], ["same-origin"], ["none"])
                    )

                def do_GET(self):
                    if not self._allowed_source(write=False):
                        self._respond(403, b"Forbidden")
                        return
                    req_path = urlsplit(self.path).path
                    if req_path == "/":
                        from vivado_mcp.tools.console_app_tools import _console_html_fingerprint

                        req_nonce = secrets.token_urlsafe(24)
                        fp = _console_html_fingerprint()
                        with parent._lock:
                            cached_html = parent._html_cache
                        if cached_html is not None and fp and cached_html[0] == fp:
                            base_html = cached_html[1]
                        else:
                            base_html = _inject_web_app_head(read_console_html())
                            if fp:
                                with parent._lock:
                                    parent._html_cache = (fp, base_html)
                        page_bytes = _inject_csp_nonce(base_html, req_nonce).encode("utf-8")
                        req_csp = (
                            "default-src 'none'; "
                            f"script-src 'nonce-{req_nonce}'; "
                            f"style-src 'nonce-{req_nonce}'; "
                            "img-src 'self' data:; "
                            "manifest-src 'self'; "
                            "connect-src 'self'; base-uri 'none'; "
                            "frame-ancestors 'none'; "
                            "form-action 'none'; object-src 'none'"
                        )
                        self._respond(
                            200,
                            page_bytes,
                            "text/html; charset=utf-8",
                            csp_header=req_csp,
                            allow_gzip=True,
                        )
                        return
                    if req_path == "/icon.png":
                        icon_bytes = _read_web_asset("icon.png")
                        if icon_bytes:
                            self._respond(200, icon_bytes, "image/png")
                        else:
                            self._respond(404, b"Not found")
                        return
                    if req_path == "/favicon.ico":
                        ico_bytes = _read_web_asset("favicon.ico")
                        if ico_bytes:
                            self._respond(200, ico_bytes, "image/x-icon")
                        else:
                            self._respond(204, b"")
                        return
                    if req_path == "/manifest.webmanifest":
                        self._respond(
                            200,
                            _WEB_APP_MANIFEST_BYTES,
                            "application/manifest+json; charset=utf-8",
                        )
                        return
                    if req_path == "/api/health":
                        self._json(
                            200,
                            {
                                "app": _CONSOLE_APP_ID,
                                "pid": os.getpid(),
                                "port": int(self.server.server_address[1]),
                                "standalone": is_standalone_console_mode(),
                            },
                        )
                        return
                    if req_path == "/api/unified/bundles":
                        self._json(200, {"bundles": list_pinned_bundles()})
                        return
                    if req_path == "/api/unified/targets":
                        listing = list_deployment_targets()
                        active_t = get_target(listing["active_id"])
                        st_h, raw_h, _ = proxy_vitis_request(
                            active_t, "GET", "/api/health", timeout=0.8
                        )
                        health_info: dict[str, Any] = {"online": st_h == 200}
                        if st_h == 200:
                            try:
                                parsed_h = json.loads(raw_h.decode("utf-8"))
                                if isinstance(parsed_h, dict):
                                    health_info.update(parsed_h)
                            except (UnicodeError, json.JSONDecodeError):
                                pass
                        listing["active_health"] = health_info
                        self._json(200, listing)
                        return
                    if req_path in {"/vitis-api/health", "/vitis-api/state"}:
                        qs = parse_qs(urlsplit(self.path).query)
                        tid = (qs.get("target") or [""])[0].strip() or None
                        try:
                            tgt = get_target(tid)
                        except ValueError as exc:
                            self._json(400, {"error": str(exc)})
                            return
                        sub = "/api/health" if req_path.endswith("/health") else "/api/state"
                        timeout = 1.5 if sub == "/api/health" else 20.0
                        st_p, raw_p, ctype_p = proxy_vitis_request(
                            tgt, "GET", sub, timeout=timeout
                        )
                        if (
                            st_p == 503
                            and sub == "/api/state"
                            and tgt.get("id") == "local"
                        ):
                            ensured = ensure_local_vitis_console()
                            if ensured.get("ok"):
                                st_p, raw_p, ctype_p = proxy_vitis_request(
                                    tgt, "GET", sub, timeout=timeout
                                )
                        self._respond(st_p, raw_p, ctype_p, allow_gzip=True)
                        return
                    if req_path == "/api/state":
                        try:
                            qs_s = parse_qs(urlsplit(self.path).query)
                            want_fresh = (qs_s.get("fresh") or [""])[0] == "1"
                            use_ttl = not os.environ.get("PYTEST_CURRENT_TEST") and not want_fresh
                            now_m = time.monotonic()
                            cached_entry: tuple[float, bytes, bytes, str] | None = None
                            should_bg = False

                            def _compute_and_store_state() -> tuple[bytes, bytes, str]:
                                state_obj, _, _ = parent._run_coro(
                                    lambda: collect_console_state(app_ctx)
                                )
                                with parent._lock:
                                    seq = parent._selection_seq
                                    sel_job = parent._selected_job_id
                                    sel_insp = parent._selected_inspected_path
                                if seq:
                                    state_obj["selection_seq"] = seq
                                    if sel_job:
                                        state_obj["selected_job_id"] = sel_job
                                    if sel_insp:
                                        state_obj["selected_inspected_path"] = sel_insp
                                rbytes = json.dumps(
                                    state_obj, ensure_ascii=False, allow_nan=False
                                ).encode("utf-8")
                                et = _etag_state_digest(state_obj)
                                gbytes = gzip.compress(rbytes, compresslevel=4)
                                if not os.environ.get("PYTEST_CURRENT_TEST"):
                                    with parent._lock:
                                        parent._state_cache = (
                                            time.monotonic(),
                                            rbytes,
                                            gbytes,
                                            et,
                                        )
                                return rbytes, gbytes, et

                            if use_ttl:
                                with parent._lock:
                                    if parent._state_cache is not None:
                                        cached_entry = parent._state_cache
                                        age = now_m - cached_entry[0]
                                        if age >= 2.0 and not parent._state_refreshing:
                                            parent._state_refreshing = True
                                            should_bg = True
                            if should_bg:
                                def _bg_refresh() -> None:
                                    try:
                                        _compute_and_store_state()
                                    except Exception:
                                        pass
                                    finally:
                                        with parent._lock:
                                            parent._state_refreshing = False

                                threading.Thread(target=_bg_refresh, daemon=True).start()
                            if cached_entry is not None:
                                _, raw_bytes, gz_bytes, etag = cached_entry
                            else:
                                raw_bytes, gz_bytes, etag = _compute_and_store_state()
                            inm = (self.headers.get("If-None-Match") or "").strip()
                            if inm and inm == etag:
                                self._respond(
                                    304,
                                    b"",
                                    extra_headers={"ETag": etag},
                                )
                                return
                            self._respond(
                                200,
                                raw_bytes,
                                "application/json; charset=utf-8",
                                extra_headers={"ETag": etag},
                                precompressed_gzip=gz_bytes,
                            )
                        except Exception:
                            self._json(503, {"error": "State unavailable"})
                        return
                    self._respond(404, b"Not found")

                def do_POST(self):
                    if not self._allowed_source(write=True):
                        self._respond(403, b"Forbidden")
                        return
                    req_path = urlsplit(self.path).path
                    if req_path == "/vitis-api/action":
                        lengths = self.headers.get_all("Content-Length", [])
                        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
                            self._json(400, {"error": "无效的请求长度"})
                            return
                        try:
                            length = int(lengths[0])
                            if length > _MAX_BODY:
                                self._json(413, {"error": "请求体超过 64 KiB 限制"})
                                return
                            raw = self.rfile.read(length)
                            parsed_body = json.loads(raw.decode("utf-8"))
                            if not isinstance(parsed_body, dict):
                                raise ValueError("请求体必须是 JSON 对象")
                            qs = parse_qs(urlsplit(self.path).query)
                            tid = (qs.get("target") or [""])[0].strip() or None
                            tgt = get_target(tid)
                            act_name = str(parsed_body.get("action") or "")
                            long_set = {
                                "bundle_deploy",
                                "debug_bringup",
                                "build_component",
                                "package_boot_image",
                                "inspect_elf_audit",
                                "hw_probes",
                                "jtag_probe_targets",
                                "jtag_target_control",
                                "jtag_memory",
                            }
                            t_out = 360.0 if act_name in long_set else 45.0
                            st_p, raw_p, ctype_p = proxy_vitis_request(
                                tgt, "POST", "/api/action", body=raw, timeout=t_out
                            )
                            if st_p == 503 and tgt.get("id") == "local":
                                ensured = ensure_local_vitis_console()
                                if ensured.get("ok"):
                                    st_p, raw_p, ctype_p = proxy_vitis_request(
                                        tgt, "POST", "/api/action", body=raw, timeout=t_out
                                    )
                            self._respond(st_p, raw_p, ctype_p, allow_gzip=True)
                        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                            self._json(400, {"error": str(exc)})
                        return
                    if req_path == "/api/unified/browse-dir":
                        lengths = self.headers.get_all("Content-Length", [])
                        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
                            self._json(400, {"error": "无效的请求长度"})
                            return
                        try:
                            length = int(lengths[0])
                            if length > _MAX_BODY:
                                self._json(413, {"error": "请求体超过 64 KiB 限制"})
                                return
                            raw = self.rfile.read(length) if length > 0 else b"{}"
                            body = json.loads(raw.decode("utf-8")) if raw else {}
                            if not isinstance(body, dict):
                                raise ValueError("请求体必须是 JSON 对象")
                            res = browse_local_directory(
                                str(body.get("initial_dir") or ""),
                                title=str(
                                    body.get("title") or "选择部署包目录 (board_bundle)"
                                ),
                            )
                            self._json(200, res)
                        except RuntimeError as exc:
                            self._json(409, {"error": str(exc)})
                        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                            self._json(400, {"error": str(exc)})
                        return
                    if req_path == "/api/unified/browse-file":
                        lengths = self.headers.get_all("Content-Length", [])
                        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
                            self._json(400, {"error": "无效的请求长度"})
                            return
                        try:
                            length = int(lengths[0])
                            if length > _MAX_BODY:
                                self._json(413, {"error": "请求体超过 64 KiB 限制"})
                                return
                            raw = self.rfile.read(length) if length > 0 else b"{}"
                            body = json.loads(raw.decode("utf-8")) if raw else {}
                            if not isinstance(body, dict):
                                raise ValueError("请求体必须是 JSON 对象")
                            res = browse_local_file(
                                str(body.get("initial_path") or ""),
                                title=str(body.get("title") or "选择文件"),
                                filter_kind=str(body.get("filter_kind") or ""),
                            )
                            self._json(200, res)
                        except RuntimeError as exc:
                            self._json(409, {"error": str(exc)})
                        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                            self._json(400, {"error": str(exc)})
                        return
                    if req_path == "/api/unified/launch-board":
                        lengths = self.headers.get_all("Content-Length", [])
                        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
                            self._json(400, {"error": "无效的请求长度"})
                            return
                        try:
                            length = int(lengths[0])
                            if length > _MAX_BODY:
                                self._json(413, {"error": "请求体超过 64 KiB 限制"})
                                return
                            raw = self.rfile.read(length) if length > 0 else b"{}"
                            body = json.loads(raw.decode("utf-8")) if raw else {}
                            if not isinstance(body, dict):
                                raise ValueError("请求体必须是 JSON 对象")
                            port_raw = body.get("port", DEFAULT_BOARD_PORT)
                            if isinstance(port_raw, bool) or not isinstance(port_raw, int):
                                raise ValueError("端口必须是 1024-65535 之间的整数")
                            if not (1024 <= port_raw <= 65535):
                                raise ValueError("端口必须是 1024-65535 之间的整数")
                            res = launch_otter_board(port=port_raw)
                            self._json(200 if res.get("ok") else 503, res)
                        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                            self._json(400, {"error": str(exc)})
                        return
                    if req_path == "/api/unified/bundles":
                        lengths = self.headers.get_all("Content-Length", [])
                        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
                            self._json(400, {"error": "无效的请求长度"})
                            return
                        try:
                            length = int(lengths[0])
                            if length > _MAX_BODY:
                                self._json(413, {"error": "请求体超过 64 KiB 限制"})
                                return
                            body = json.loads(self.rfile.read(length).decode("utf-8"))
                            op = str(body.get("op") or "").strip().lower()
                            if op == "pin":
                                bundles = pin_bundle_dir(
                                    str(body.get("bundle_dir") or ""),
                                    label=str(body.get("label") or ""),
                                )
                                self._json(200, {"ok": True, "bundles": bundles})
                            elif op == "unpin":
                                bundles = unpin_bundle_dir(str(body.get("bundle_dir") or ""))
                                self._json(200, {"ok": True, "bundles": bundles})
                            elif op == "resolve_drop":
                                resolved = resolve_dropped_path(str(body.get("path") or ""))
                                if resolved.get("kind") == "bundle_dir":
                                    bundles = pin_bundle_dir(resolved["bundle_dir"])
                                    resolved["bundles"] = bundles
                                self._json(200, {"ok": True, **resolved})
                            else:
                                raise ValueError(f"不支持的 op：{op!r}")
                        except (
                            ValueError,
                            FileNotFoundError,
                            UnicodeError,
                            json.JSONDecodeError,
                        ) as exc:
                            self._json(400, {"error": str(exc)})
                        return
                    if req_path == "/api/unified/kill-all-orphans":
                        try:
                            _, viv_res = parent._run_coro(
                                lambda: execute_console_action(
                                    app_ctx, action="kill_all_orphans"
                                ),
                                timeout=45.0,
                            )
                            viv_killed = int(
                                len(viv_res.get("killed") or [])
                                if isinstance(viv_res, dict)
                                else 0
                            )
                            reclaimed = float(
                                viv_res.get("reclaimed_mb") or 0.0
                                if isinstance(viv_res, dict)
                                else 0.0
                            )
                            vit_killed = 0
                            locks_cleaned = 0
                            try:
                                local_tgt = get_target("local")
                                raw_v = json.dumps(
                                    {"action": "kill_all_orphans", "payload": {}}
                                ).encode("utf-8")
                                st_v, out_v, _ = proxy_vitis_request(
                                    local_tgt, "POST", "/api/action", body=raw_v, timeout=30.0
                                )
                                if st_v == 200:
                                    parsed_v = json.loads(out_v.decode("utf-8"))
                                    if isinstance(parsed_v, dict):
                                        vit_killed = int(parsed_v.get("killed_count") or 0)
                                        locks_cleaned = int(parsed_v.get("locks_cleaned") or 0)
                                        reclaimed += float(parsed_v.get("reclaimed_mb") or 0.0)
                            except Exception:
                                pass
                            total_k = viv_killed + vit_killed
                            if total_k == 0 and locks_cleaned == 0:
                                msg = "当前没有需要清理的残留 EDA 进程"
                            else:
                                parts = []
                                if total_k:
                                    parts.append(
                                        f"已清理 {total_k} 个残留进程"
                                        f"（Vivado {viv_killed} / Vitis {vit_killed}，"
                                        f"释放约 {reclaimed:.0f} MB）"
                                    )
                                if locks_cleaned:
                                    parts.append(f"释放 {locks_cleaned} 个失效锁")
                                msg = " · ".join(parts)
                            self._json(
                                200,
                                {
                                    "ok": True,
                                    "vivado_killed": viv_killed,
                                    "vitis_killed": vit_killed,
                                    "locks_cleaned": locks_cleaned,
                                    "reclaimed_mb": round(reclaimed, 1),
                                    "message": msg,
                                },
                            )
                        except Exception as exc:
                            self._json(500, {"error": str(exc)})
                        return
                    if req_path == "/api/unified/targets":
                        lengths = self.headers.get_all("Content-Length", [])
                        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
                            self._json(400, {"error": "无效的请求长度"})
                            return
                        try:
                            length = int(lengths[0])
                            if length > _MAX_BODY:
                                self._json(413, {"error": "请求体超过 64 KiB 限制"})
                                return
                            body = json.loads(self.rfile.read(length).decode("utf-8"))
                            op = str(body.get("op") or "").strip().lower()
                            if op == "select":
                                res = set_active_target(str(body.get("id") or ""))
                                self._json(200, res)
                            elif op == "save":
                                res = upsert_deployment_target(
                                    target_id=str(body.get("id") or ""),
                                    label=str(body.get("label") or ""),
                                    url=str(body.get("url") or ""),
                                    token=str(body.get("token") or ""),
                                    mode=str(body.get("mode") or "field_edge"),
                                )
                                self._json(200, res)
                            elif op == "delete":
                                res = delete_deployment_target(str(body.get("id") or ""))
                                self._json(200, res)
                            elif op == "ensure_local":
                                res = ensure_local_vitis_console()
                                self._json(200 if res.get("ok") else 503, res)
                            else:
                                raise ValueError(f"不支持的 op：{op!r}")
                        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                            self._json(400, {"error": str(exc)})
                        return
                    if req_path == "/api/unified/sync-bundle":
                        lengths = self.headers.get_all("Content-Length", [])
                        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
                            self._json(400, {"error": "无效的请求长度"})
                            return
                        try:
                            length = int(lengths[0])
                            if length > _MAX_BODY:
                                self._json(413, {"error": "请求体超过 64 KiB 限制"})
                                return
                            body = json.loads(self.rfile.read(length).decode("utf-8"))
                            bundle_dir = str(body.get("bundle_dir") or "").strip()
                            if not bundle_dir:
                                raise ValueError("缺少 bundle_dir")
                            tid = str(body.get("target_id") or "").strip() or None
                            tgt = get_target(tid)
                            sync_res = delta_sync_bundle_to_target(
                                bundle_dir,
                                tgt,
                                bundle_name=str(body.get("bundle_name") or ""),
                            )
                            deploy_res = None
                            deploy_mode = str(body.get("deploy_mode") or "").strip().lower()
                            if deploy_mode in {"program_run", "program_fpga", "reload_app"}:
                                deploy_payload: dict[str, Any] = {
                                    "bundle_dir": sync_res["remote_bundle_dir"],
                                    "deploy_mode": deploy_mode,
                                }
                                for opt_k in ("host", "port", "session_id", "auto_resume"):
                                    if opt_k in body and body[opt_k] is not None:
                                        deploy_payload[opt_k] = body[opt_k]
                                raw_d = json.dumps(
                                    {"action": "bundle_deploy", "payload": deploy_payload}
                                ).encode("utf-8")
                                st_d, out_d, _ = proxy_vitis_request(
                                    tgt, "POST", "/api/action", body=raw_d, timeout=360.0
                                )
                                raw_text = out_d.decode("utf-8", errors="replace")
                                try:
                                    parsed_d = json.loads(raw_text)
                                    if not isinstance(parsed_d, dict):
                                        parsed_d = {"error": raw_text[:300]}
                                except json.JSONDecodeError:
                                    parsed_d = {"error": raw_text[:300]}
                                if st_d != 200:
                                    err_msg = parsed_d.get("error") or f"HTTP {st_d}"
                                    self._json(
                                        st_d,
                                        {"error": err_msg, "sync": sync_res, "deploy": parsed_d},
                                    )
                                    return
                                deploy_res = parsed_d
                            self._json(
                                200,
                                {"ok": True, "sync": sync_res, "deploy": deploy_res},
                            )
                        except (ValueError, FileNotFoundError, UnicodeError) as exc:
                            self._json(400, {"error": str(exc)})
                        except RuntimeError as exc:
                            self._json(502, {"error": str(exc)})
                        return
                    if self.path != "/api/action":
                        self._respond(404, b"Not found")
                        return

                    lengths = self.headers.get_all("Content-Length", [])
                    types = self.headers.get_all("Content-Type", [])
                    if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
                        self._json(400, {"error": "无效的请求长度"})
                        return
                    if len(types) != 1 or types[0].lower() not in {
                        "application/json",
                        "application/json; charset=utf-8",
                    }:
                        self._json(415, {"error": "仅接受 UTF-8 JSON 请求"})
                        return

                    try:
                        if not lengths[0].isascii() or not lengths[0].isdecimal():
                            raise ValueError("Invalid Content-Length")
                        length = int(lengths[0])
                        if length > _MAX_BODY:
                            self._json(413, {"error": "请求体超过 64 KiB 限制"})
                            return
                        raw = self.rfile.read(length)
                        if len(raw) != length:
                            raise ValueError("Incomplete body")
                        req = _validate_action_payload(
                            json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
                        )
                    except (ValueError, UnicodeError, RecursionError, TimeoutError) as exc:
                        self._json(400, {"error": str(exc)})
                        return

                    try:
                        act_name = req["action"]
                        if act_name in {"remote_submit", "remote_fetch"}:
                            act_timeout = 180.0
                        elif act_name in {"extract_hier_utilization"}:
                            act_timeout = 120.0
                        elif act_name in {"remote_probe", "remote_refresh", "remote_logs"}:
                            act_timeout = 35.0
                        else:
                            act_timeout = 20.0
                        _, structured = parent._run_coro(
                            lambda: execute_console_action(
                                app_ctx,
                                action=act_name,
                                path=req.get("path"),
                                job_id=req.get("job_id"),
                                report_path=req.get("report_path"),
                                max_lines=req.get("max_lines", 300),
                                pid=req.get("pid"),
                                force=bool(req.get("force", False)),
                                host=req.get("host"),
                                handle=req.get("handle"),
                                target=req.get("target"),
                                reference=req.get("reference"),
                                jobs=req.get("jobs"),
                                goal=req.get("goal"),
                            ),
                            timeout=act_timeout,
                        )
                        parent.invalidate_state_cache()
                        self._json(200, structured)
                    except KeyError:
                        self._json(404, {"error": f"未找到任务: {req.get('job_id')}"})
                    except RuntimeError as exc:
                        self._json(409, {"error": str(exc)})
                    except (ValueError, FileNotFoundError, OSError) as exc:
                        self._json(400, {"error": str(exc)})
                    except Exception:
                        self._json(500, {"error": "Action failed"})

                def _unsupported(self):
                    self._respond(405, b"Method not allowed")

                do_PUT = _unsupported
                do_DELETE = _unsupported
                do_PATCH = _unsupported
                do_OPTIONS = _unsupported
                do_HEAD = _unsupported
                do_CONNECT = _unsupported
                do_TRACE = _unsupported

            server = _ConsoleServer((self._host, self._port), Handler)
            self._server = server
            self._url = f"http://127.0.0.1:{server.server_address[1]}/"
            self._thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.1},
                name="vivado-console-http",
                daemon=True,
            )
            self._thread.start()
            return self._url

    def close(self) -> None:
        """关闭本地 HTTP 服务。"""
        with self._lock:
            if self._server is None:
                return
            self._server.shutdown()
            self._server.server_close()
            if self._thread is not None:
                self._thread.join(timeout=2)
            self._server = None
            self._thread = None
            self._url = ""

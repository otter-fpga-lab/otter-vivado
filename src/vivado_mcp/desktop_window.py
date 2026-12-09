"""Frameless, theme-integrated Windows desktop window for Otter Vivado Console (pywebview)."""

from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from importlib.resources import files as pkg_files
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ENV_DESKTOP_SHELL = "OTTER_CONSOLE_DESKTOP_SHELL"
DEFAULT_WINDOW_TITLE = "Vivado 控制台 · Otter Vivado"

THEME_CHROME: dict[str, dict[str, Any]] = {
    "macos": {"bg": "#1E1E20", "dark_mode": 1, "border_colorref": 0x00343438},
    "macos-light": {"bg": "#FFFFFF", "dark_mode": 0, "border_colorref": 0x00D8D8DC},
    "graphite": {"bg": "#1E1E20", "dark_mode": 1, "border_colorref": 0x0038383C},
    "geist": {"bg": "#000000", "dark_mode": 1, "border_colorref": 0x00262626},
    "tokyo-night": {"bg": "#1A1B26", "dark_mode": 1, "border_colorref": 0x00422E29},
    "catppuccin": {"bg": "#1E1E2E", "dark_mode": 1, "border_colorref": 0x00443231},
    "nord": {"bg": "#2E3440", "dark_mode": 1, "border_colorref": 0x0052423B},
}

_GWL_STYLE = -16
_WS_MINIMIZEBOX = 0x00020000
_WS_MAXIMIZEBOX = 0x00010000
_WS_SYSMENU = 0x00080000
_WM_NCLBUTTONDOWN = 0x00A1
_HTCAPTION = 2
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_VK_LBUTTON = 0x01
_ERROR_ALREADY_EXISTS = 183
_SW_RESTORE = 9
_SW_SHOW = 5


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MutexHandle:
    def __init__(self, handle: int):
        self._handle = handle

    def close(self) -> None:
        if self._handle and os.name == "nt":
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            self._handle = 0


def is_desktop_shell_available() -> bool:
    """Return True when Windows frameless pywebview desktop shell is available and enabled."""
    if sys.platform != "win32":
        return False
    if os.environ.get(ENV_DESKTOP_SHELL, "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    return importlib.util.find_spec("webview") is not None


def _desktop_state_dir(profile_name: str = "otter-vivado") -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", profile_name.strip()) or "otter-vivado"
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / safe / "desktop_shell"


def _read_saved_theme(state_dir: Path) -> str:
    cfg = state_dir / "desktop_theme.json"
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("theme") in THEME_CHROME:
                return str(data["theme"])
        except (OSError, ValueError):
            pass
    return "macos"


def _persist_theme(state_dir: Path, theme: str) -> None:
    if theme not in THEME_CHROME:
        return
    cfg = state_dir / "desktop_theme.json"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=state_dir,
            prefix="desktop_theme.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            json.dump({"theme": theme}, fh, ensure_ascii=False)
            tmp = Path(fh.name)
        tmp.replace(cfg)
    except OSError:
        pass


def _ensure_desktop_query(url: str) -> str:
    parsed = urlsplit(url)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "desktop"]
    params.append(("desktop", "1"))
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path or "/", urlencode(params), parsed.fragment)
    )


def _dwm_set_attr(hwnd: int, attr: int, value: int) -> None:
    if not hwnd or os.name != "nt":
        return
    try:
        dwm = ctypes.windll.dwmapi.DwmSetWindowAttribute
        dwm.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm(wintypes.HWND(hwnd), attr, ctypes.byref(ctypes.c_int(value)), 4)
    except Exception:
        pass


def _set_window_chrome_styles(hwnd: int, theme: str, *, maximized: bool = False) -> None:
    if not hwnd or os.name != "nt":
        return
    user32 = ctypes.windll.user32
    try:
        style = user32.GetWindowLongW(wintypes.HWND(hwnd), _GWL_STYLE)
        desired = style | _WS_MINIMIZEBOX | _WS_MAXIMIZEBOX | _WS_SYSMENU
        if desired != style:
            user32.SetWindowLongW(wintypes.HWND(hwnd), _GWL_STYLE, desired)
    except Exception:
        pass
    palette = THEME_CHROME.get(theme, THEME_CHROME["macos"])
    _dwm_set_attr(hwnd, 20, int(palette["dark_mode"]))  # DWMWA_USE_IMMERSIVE_DARK_MODE
    _dwm_set_attr(hwnd, 33, 1 if maximized else 2)  # DWMWA_WINDOW_CORNER_PREFERENCE
    _dwm_set_attr(hwnd, 34, int(palette["border_colorref"]))  # DWMWA_BORDER_COLOR


class DesktopWindowApi:
    """JS bridge for the frameless merged titlebar (drag, 8-edge resize, caption buttons, theme).

    All internal attributes MUST start with '_' so pywebview's recursive js_api
    introspection never walks into WinForms / .NET object graphs.
    """

    def __init__(self, state_dir: Path, initial_theme: str = "macos"):
        self._window = None
        self._state_dir = state_dir
        self._theme = initial_theme if initial_theme in THEME_CHROME else "macos"
        self._maximized = False
        self._normal_bounds = None
        self._resizing = False

    def _attach(self, window: Any) -> None:
        self._window = window

    def _form(self) -> Any:
        return getattr(self._window, "native", None) if self._window is not None else None

    def _hwnd(self) -> int:
        form = self._form()
        if form is None:
            return 0
        try:
            return int(form.Handle.ToInt64())
        except Exception:
            return 0

    def _invoke_ui(self, fn: Any) -> Any:
        form = self._form()
        if form is None:
            return None
        from System import Func, Object

        if form.InvokeRequired:
            return form.Invoke(Func[Object](fn))
        return fn()

    def _apply_chrome(self) -> None:
        def _do() -> bool:
            hwnd = self._hwnd()
            if hwnd:
                _set_window_chrome_styles(hwnd, self._theme, maximized=self._maximized)
            return True

        try:
            self._invoke_ui(_do)
        except Exception:
            pass

    def _notify_max_state(self) -> None:
        if self._window is None:
            return
        flag = "true" if self._maximized else "false"
        try:
            self._window.evaluate_js(
                f"window.__otterDesktopMax && window.__otterDesktopMax({flag});"
            )
        except Exception:
            pass

    def is_maximized(self) -> bool:
        return bool(self._maximized)

    def minimize(self) -> bool:
        if self._window is not None:
            self._window.minimize()
            return True
        return False

    def toggle_maximize(self) -> bool:
        import System.Windows.Forms as WinForms
        from System.Drawing import Size

        def _do() -> bool:
            form = self._form()
            if form is None:
                return False
            hwnd = self._hwnd()
            if not self._maximized:
                self._normal_bounds = form.Bounds
                wa = WinForms.Screen.FromControl(form).WorkingArea
                form.MaximumSize = wa.Size
                form.Bounds = wa
                self._maximized = True
            else:
                form.MaximumSize = Size(0, 0)
                if self._normal_bounds is not None:
                    form.Bounds = self._normal_bounds
                self._maximized = False
            if hwnd:
                _set_window_chrome_styles(hwnd, self._theme, maximized=self._maximized)
            return self._maximized

        result = bool(self._invoke_ui(_do))
        self._notify_max_state()
        return result

    def start_drag(self) -> bool:
        import System.Windows.Forms as WinForms
        from System.Drawing import Point, Size

        def _do() -> bool:
            form = self._form()
            if form is None:
                return False
            hwnd = self._hwnd()
            if not hwnd:
                return False
            if self._maximized:
                pt = _POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                wa = WinForms.Screen.FromControl(form).WorkingArea
                ratio = (pt.x - wa.X) / max(1, wa.Width)
                form.MaximumSize = Size(0, 0)
                if self._normal_bounds is not None:
                    nw = self._normal_bounds.Width
                    nh = self._normal_bounds.Height
                else:
                    nw = min(1440, wa.Width)
                    nh = min(920, wa.Height)
                nx = int(pt.x - nw * ratio)
                ny = max(wa.Y, pt.y - 24)
                form.Size = Size(nw, nh)
                form.Location = Point(nx, ny)
                self._maximized = False
                _set_window_chrome_styles(hwnd, self._theme, maximized=False)
            ctypes.windll.user32.ReleaseCapture()
            ctypes.windll.user32.SendMessageW(
                wintypes.HWND(hwnd), _WM_NCLBUTTONDOWN, _HTCAPTION, 0
            )
            return True

        ok = bool(self._invoke_ui(_do))
        self._notify_max_state()
        return ok

    def start_resize(self, edge: str) -> bool:
        if (
            self._maximized
            or self._resizing
            or edge not in {"n", "s", "e", "w", "nw", "ne", "sw", "se"}
        ):
            return False
        hwnd = self._hwnd()
        form = self._form()
        if not hwnd or form is None:
            return False
        user32 = ctypes.windll.user32
        start_pt = _POINT()
        rect = _RECT()
        user32.GetCursorPos(ctypes.byref(start_pt))
        user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
        min_w = max(960, int(getattr(form.MinimumSize, "Width", 960) or 960))
        min_h = max(640, int(getattr(form.MinimumSize, "Height", 640) or 640))
        self._resizing = True

        def _loop() -> None:
            try:
                cur = _POINT()
                while user32.GetAsyncKeyState(_VK_LBUTTON) & 0x8000:
                    user32.GetCursorPos(ctypes.byref(cur))
                    dx = cur.x - start_pt.x
                    dy = cur.y - start_pt.y
                    left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
                    if "w" in edge:
                        left = min(right - min_w, rect.left + dx)
                    if "e" in edge:
                        right = max(left + min_w, rect.right + dx)
                    if "n" in edge:
                        top = min(bottom - min_h, rect.top + dy)
                    if "s" in edge:
                        bottom = max(top + min_h, rect.bottom + dy)
                    user32.SetWindowPos(
                        wintypes.HWND(hwnd),
                        None,
                        int(left),
                        int(top),
                        int(right - left),
                        int(bottom - top),
                        _SWP_NOZORDER | _SWP_NOACTIVATE,
                    )
                    time.sleep(0.008)
            finally:
                self._resizing = False

        threading.Thread(target=_loop, daemon=True).start()
        return True

    def close(self) -> bool:
        def _do() -> bool:
            form = self._form()
            if form is not None:
                form.Close()
                return True
            return False

        return bool(self._invoke_ui(_do))

    def set_theme(self, theme: str) -> bool:
        if theme not in THEME_CHROME:
            return False
        self._theme = theme
        palette = THEME_CHROME[theme]
        _persist_theme(self._state_dir, theme)

        def _do() -> bool:
            from System.Drawing import Color, ColorTranslator

            form = self._form()
            if form is None:
                return False
            hwnd = self._hwnd()
            if hwnd:
                _set_window_chrome_styles(hwnd, theme, maximized=self._maximized)
            form.BackColor = ColorTranslator.FromHtml(palette["bg"])
            browser = getattr(form, "browser", None)
            wv = getattr(browser, "webview", None) if browser is not None else None
            if wv is not None:
                hx = palette["bg"].lstrip("#")
                wv.DefaultBackgroundColor = Color.FromArgb(
                    255, int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
                )
            return True

        try:
            return bool(self._invoke_ui(_do))
        except Exception:
            return False


def _claim_single_instance(
    profile_name: str,
    window_title: str,
    target_url: str,
    state_dir: Path,
) -> _MutexHandle | None:
    if os.name != "nt":
        return _MutexHandle(0)
    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    safe = re.sub(r"[^A-Za-z0-9_]+", "_", profile_name.strip()) or "otter_vivado"
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, f"Local\\OtterConsoleDesktop_{safe}")
    if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
        parsed = urlsplit(target_url)
        if parsed.query:
            try:
                state_dir.mkdir(parents=True, exist_ok=True)
                (state_dir / "pending_nav.txt").write_text(
                    _ensure_desktop_query(target_url), encoding="utf-8"
                )
            except OSError:
                pass
        hwnd = user32.FindWindowW(None, window_title)
        if hwnd:
            if user32.IsIconic(wintypes.HWND(hwnd)):
                user32.ShowWindow(wintypes.HWND(hwnd), _SW_RESTORE)
            else:
                user32.ShowWindow(wintypes.HWND(hwnd), _SW_SHOW)
            user32.SetForegroundWindow(wintypes.HWND(hwnd))
        if handle:
            kernel32.CloseHandle(wintypes.HANDLE(handle))
        return None
    return _MutexHandle(int(handle or 0))


def _resolve_icon_path() -> Path | None:
    cand = Path(__file__).resolve().parent / "web" / "favicon.ico"
    if cand.is_file():
        return cand
    try:
        res = Path(str(pkg_files("vivado_mcp").joinpath("web/favicon.ico")))
        if res.is_file():
            return res
    except Exception:
        pass
    return None


def _preferred_pythonw() -> str:
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.name.lower() == "python.exe":
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            return str(pyw)
    return str(exe)


def spawn_desktop_window(
    url: str,
    *,
    profile_name: str = "otter-vivado",
    width: int = 1440,
    height: int = 920,
) -> bool:
    """Spawn a detached frameless WebView2 window process for the given loopback Console URL."""
    if not is_desktop_shell_available():
        return False
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost"}:
        return False

    # If cross-launching companion Otter Vitis Console, delegate to its sibling venv if present.
    if profile_name == "otter-vitis":
        repo_root = Path(__file__).resolve().parents[2]
        sibling_pyw = repo_root.parent / "otter-vitis" / ".venv" / "Scripts" / "pythonw.exe"
        if sibling_pyw.is_file():
            cmd = [
                str(sibling_pyw),
                "-B",
                "-m",
                "vitis_mcp",
                "desktop-window",
                "--url",
                url,
                "--width",
                str(max(960, int(width))),
                "--height",
                str(max(640, int(height))),
            ]
        else:
            return False
    else:
        cmd = [
            _preferred_pythonw(),
            "-B",
            "-m",
            "vivado_mcp",
            "desktop-window",
            "--url",
            url,
            "--profile",
            profile_name,
            "--width",
            str(max(960, int(width))),
            "--height",
            str(max(640, int(height))),
        ]

    kwargs: dict[str, Any] = {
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
        return False


def run_desktop_window(
    url: str,
    *,
    profile_name: str = "otter-vivado",
    title: str = DEFAULT_WINDOW_TITLE,
    width: int = 1440,
    height: int = 920,
    auto_close_sec: float = 0.0,
) -> int:
    """Open the frameless merged-titlebar Vivado Console desktop window (blocks until closed)."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError(f"仅允许打开本机回环控制台地址：{url!r}")

    state_dir = _desktop_state_dir(profile_name)
    state_dir.mkdir(parents=True, exist_ok=True)
    mutex = _claim_single_instance(profile_name, title, url, state_dir)
    if mutex is None:
        return 0

    stop_watch = threading.Event()
    try:
        import webview

        theme = _read_saved_theme(state_dir)
        bg_color = THEME_CHROME.get(theme, THEME_CHROME["macos"])["bg"]
        api = DesktopWindowApi(state_dir, initial_theme=theme)
        desktop_url = _ensure_desktop_query(url)

        window = webview.create_window(
            title,
            desktop_url,
            width=max(960, int(width)),
            height=max(640, int(height)),
            min_size=(960, 640),
            frameless=True,
            easy_drag=False,
            shadow=True,
            background_color=bg_color,
            text_select=True,
            js_api=api,
        )
        api._attach(window)
        window.events.shown += api._apply_chrome
        window.events.closed += stop_watch.set

        nav_file = state_dir / "pending_nav.txt"

        def _watch_pending_nav() -> None:
            while not stop_watch.wait(0.35):
                if not nav_file.is_file():
                    continue
                try:
                    next_url = nav_file.read_text(encoding="utf-8").strip()
                    nav_file.unlink(missing_ok=True)
                except OSError:
                    continue
                np = urlsplit(next_url)
                if np.scheme in {"http", "https"} and np.hostname in {"127.0.0.1", "localhost"}:
                    try:
                        window.load_url(next_url)
                    except Exception:
                        pass

        threading.Thread(target=_watch_pending_nav, daemon=True).start()

        if auto_close_sec > 0:
            def _auto_close() -> None:
                if not stop_watch.wait(auto_close_sec):
                    api.close()

            threading.Thread(target=_auto_close, daemon=True).start()

        profile_dir = state_dir / "webview_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        start_kwargs: dict[str, Any] = {
            "gui": "edgechromium",
            "debug": False,
            "private_mode": False,
            "storage_path": str(profile_dir),
        }
        icon_file = _resolve_icon_path()
        if icon_file is not None:
            start_kwargs["icon"] = str(icon_file)
        webview.start(**start_kwargs)
        return 0
    finally:
        stop_watch.set()
        mutex.close()


def desktop_window_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vivado-mcp desktop-window")
    parser.add_argument("--url", required=True)
    parser.add_argument("--profile", default="otter-vivado")
    parser.add_argument("--title", default=DEFAULT_WINDOW_TITLE)
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=920)
    parser.add_argument("--auto-close-sec", type=float, default=0.0)
    args = parser.parse_args(argv)
    return run_desktop_window(
        args.url,
        profile_name=args.profile,
        title=args.title,
        width=args.width,
        height=args.height,
        auto_close_sec=args.auto_close_sec,
    )

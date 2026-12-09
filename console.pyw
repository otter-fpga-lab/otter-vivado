"""Zero-console desktop launcher for standalone always-on Otter Vivado Console."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


def main() -> int:
    import threading

    from vivado_mcp.console_http import (
        ENV_CONSOLE_APP_WINDOW,
        open_console_app_window,
        preferred_console_port,
        probe_existing_console_hub,
        spawn_standalone_console_hub,
    )
    from vivado_mcp.desktop_window import is_desktop_shell_available, run_desktop_window

    prefer_browser = "--browser" in sys.argv[1:]
    app_window_disabled = os.environ.get(ENV_CONSOLE_APP_WINDOW, "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }
    use_desktop = (
        not prefer_browser and not app_window_disabled and is_desktop_shell_available()
    )
    port = preferred_console_port()
    url_box: list[str | None] = [None]

    def _ensure_hub() -> None:
        found = probe_existing_console_hub(port)
        if not found:
            found = spawn_standalone_console_hub(port, wait_ready_sec=6.0)
        url_box[0] = found

    if use_desktop:
        # Overlap HTTP hub check/spawn with pywebview/pythonnet cold import.
        t = threading.Thread(target=_ensure_hub, daemon=True)
        t.start()
        try:
            import webview  # noqa: F401
        except Exception:
            pass
        t.join()
        url = url_box[0]
        if not url:
            return 1
        return run_desktop_window(url)

    _ensure_hub()
    url = url_box[0]
    if not url:
        return 1
    open_console_app_window(url, prefer_browser=prefer_browser)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())

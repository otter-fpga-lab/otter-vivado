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
    port = preferred_console_port()
    url = probe_existing_console_hub(port)
    if not url:
        url = spawn_standalone_console_hub(port, wait_ready_sec=6.0)
    if not url:
        return 1
    if not prefer_browser and not app_window_disabled and is_desktop_shell_available():
        return run_desktop_window(url)
    open_console_app_window(url, prefer_browser=prefer_browser)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())

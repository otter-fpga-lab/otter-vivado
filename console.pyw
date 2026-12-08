"""Zero-console desktop launcher for standalone always-on Otter Vivado Console."""

from __future__ import annotations

import os
import sys
import webbrowser
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


def main() -> int:
    from vivado_mcp.console_http import (
        preferred_console_port,
        probe_existing_console_hub,
        spawn_standalone_console_hub,
    )

    port = preferred_console_port()
    url = probe_existing_console_hub(port)
    if not url:
        url = spawn_standalone_console_hub(port, wait_ready_sec=6.0)
    if url:
        webbrowser.open(url)
        return 0
    return 1


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())

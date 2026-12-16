"""Cross-agent, PID-checked hardware & EDA lease registry (`otter.eda_lease.v1`).

Mirrors the exact on-disk layout used by `otter-vitis` (`%LOCALAPPDATA%/otter-eda/leases` on
Windows, `~/.cache/otter-eda/leases` on POSIX) so Vivado, Vitis, and any future AI client
share board ownership, Safe-Observe events, and latest ILA captures with zero daemon lock-in.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ENV_LEASES_DIR = "OTTER_EDA_LEASES_DIR"
LEASE_SCHEMA = "otter.eda_lease.v1"
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_LOCK = threading.Lock()
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _base_dir() -> Path:
    override = os.environ.get(ENV_LEASES_DIR, "").strip()
    if override:
        return Path(override).expanduser()
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return Path(tempfile.gettempdir()) / f"otter-eda-pytest-{os.getpid()}"
    if sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        root = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return root / "otter-eda"


def leases_dir() -> Path:
    return _base_dir() / "leases"


def latest_capture_path() -> Path:
    return _base_dir() / "latest_capture.json"


def _safe_filename(lease_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(lease_id or "lease").strip()).strip("._-")
    return (cleaned or "lease")[:96] + ".json"


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD(0)
            ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == _STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f"{path.stem}.",
        suffix=".tmp",
        delete=False,
    ) as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        tmp = Path(fh.name)
    try:
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


def upsert_lease(
    *,
    lease_id: str,
    kind: str,
    target: str,
    client: str,
    owner_pid: int | None = None,
    worker_pids: list[int] | None = None,
    label: str = "",
    event: dict[str, Any] | None = None,
    latest_capture: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = time.time()
    lid = str(lease_id or "").strip()
    if not lid:
        raise ValueError("lease_id 不能为空")
    path = leases_dir() / _safe_filename(lid)
    with _LOCK:
        existing: dict[str, Any] = {}
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = raw
            except (OSError, ValueError):
                existing = {}
        events = list(existing.get("recent_events") or [])
        if isinstance(event, dict) and event:
            ev = dict(event)
            ev.setdefault("ts", now)
            events.append(ev)
            events = events[-12:]
        w_pids = [
            int(p)
            for p in (worker_pids if worker_pids is not None else existing.get("worker_pids") or [])
            if isinstance(p, int) and not isinstance(p, bool) and p > 0
        ]
        opid = int(owner_pid) if isinstance(owner_pid, int) and owner_pid > 0 else os.getpid()
        record: dict[str, Any] = {
            "schema": LEASE_SCHEMA,
            "lease_id": lid,
            "kind": str(kind or "jtag"),
            "target": str(target or ""),
            "client": str(client or "外部"),
            "owner_pid": opid,
            "worker_pids": sorted(set(w_pids)),
            "label": str(label or existing.get("label") or ""),
            "started_at": float(existing.get("started_at") or now),
            "updated_at": now,
            "recent_events": events,
            "latest_capture": (
                dict(latest_capture)
                if isinstance(latest_capture, dict)
                else existing.get("latest_capture")
            ),
        }
        _atomic_write_json(path, record)
        return record


def release_lease(lease_id: str) -> None:
    if not lease_id:
        return
    path = leases_dir() / _safe_filename(lease_id)
    with _LOCK:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def list_active_leases(
    *,
    kind: str | None = None,
    target: str | None = None,
    prune_dead: bool = True,
) -> list[dict[str, Any]]:
    ldir = leases_dir()
    if not ldir.is_dir():
        return []
    active: list[dict[str, Any]] = []
    with _LOCK:
        for fp in sorted(ldir.glob("*.json")):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            opid = data.get("owner_pid")
            if not _pid_alive(opid if isinstance(opid, int) else None):
                if prune_dead:
                    with contextlib.suppress(OSError):
                        fp.unlink(missing_ok=True)
                continue
            if kind and str(data.get("kind") or "") != kind:
                continue
            if target and str(data.get("target") or "") != target:
                continue
            raw_wpids = data.get("worker_pids") or []
            live_wpids = [
                int(p)
                for p in raw_wpids
                if isinstance(p, int) and not isinstance(p, bool) and _pid_alive(p)
            ]
            item = dict(data)
            item["worker_pids"] = live_wpids
            active.append(item)
    active.sort(key=lambda r: float(r.get("updated_at") or 0.0), reverse=True)
    return active


def record_shared_capture(
    *,
    client: str,
    target: str,
    ila_name: str,
    file_path: str,
    summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fp = str(Path(file_path).expanduser().resolve()) if file_path else ""
    record: dict[str, Any] = {
        "schema": "otter.latest_capture.v1",
        "client": str(client or "外部"),
        "target": str(target or ""),
        "ila_name": str(ila_name or ""),
        "file_path": fp,
        "updated_at": time.time(),
        "summary": summary if isinstance(summary, dict) else None,
    }
    with _LOCK:
        _atomic_write_json(latest_capture_path(), record)
    return record


def read_latest_capture() -> dict[str, Any] | None:
    path = latest_capture_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    fp = str(data.get("file_path") or "").strip()
    if not fp or not Path(fp).is_file():
        return None
    return data

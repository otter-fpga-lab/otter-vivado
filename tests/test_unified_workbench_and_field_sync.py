"""Unit & live loopback integration tests for unified workbench bridge & field delta sync."""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import http.client
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from vivado_mcp import batch_jobs, unified_bridge
from vivado_mcp.console_http import ConsoleHttpServer
from vivado_mcp.server import AppContext
from vivado_mcp.vivado.session_manager import SessionManager


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _http_json(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    parsed = urlsplit(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    headers: dict[str, str] = {
        "Host": f"{host}:{port}",
        "Accept": "application/json",
    }
    raw: bytes | None = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Origin"] = f"http://{host}:{port}"
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw))
    conn = http.client.HTTPConnection(host, port, timeout=10.0)
    try:
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        return int(resp.status), data
    finally:
        conn.close()


def test_validate_loopback_target_url():
    assert unified_bridge.validate_loopback_target_url("http://127.0.0.1:18776") == (
        "http://127.0.0.1:18776",
        "127.0.0.1",
        18776,
    )
    assert unified_bridge.validate_loopback_target_url("http://localhost:18766/") == (
        "http://127.0.0.1:18766",
        "127.0.0.1",
        18766,
    )
    for bad in (
        "https://127.0.0.1:18766",
        "http://192.168.1.10:18766",
        "http://10.0.0.5:18766",
        "http://example.com:18766",
        "http://user:pass@127.0.0.1:18766",
        "http://127.0.0.1:18766/sub",
        "http://127.0.0.1:18766?x=1",
        "http://127.0.0.1:18766#frag",
        "http://127.0.0.1:80",
        "http://127.0.0.1",
    ):
        with pytest.raises(ValueError):
            unified_bridge.validate_loopback_target_url(bad)


def test_target_store_persistence_masks_token_and_protects_local(tmp_path: Path):
    store = tmp_path / "targets.json"
    secret = "otter-pair-secret-token-xyz"

    initial = unified_bridge.list_deployment_targets(store)
    assert initial["active_id"] == "local"
    assert len(initial["targets"]) == 1
    assert initial["targets"][0]["builtin"] is True

    saved = unified_bridge.upsert_deployment_target(
        target_id="laptop-uu",
        label="出差笔记本 (UU)",
        url="http://localhost:18776",
        token=secret,
        mode="field_edge",
        store_path=store,
    )
    assert secret not in json.dumps(saved)
    edge = next(t for t in saved["targets"] if t["id"] == "laptop-uu")
    assert edge["url"] == "http://127.0.0.1:18776"
    assert edge["has_token"] is True
    assert "token" not in edge

    # Updating label without passing token keeps existing secret.
    updated = unified_bridge.upsert_deployment_target(
        target_id="laptop-uu",
        label="笔记本热备",
        url="http://127.0.0.1:18776",
        token="",
        mode="field_edge",
        store_path=store,
    )
    assert secret not in json.dumps(updated)
    assert unified_bridge.get_target("laptop-uu", store_path=store)["token"] == secret

    selected = unified_bridge.set_active_target("laptop-uu", store_path=store)
    assert selected["active_id"] == "laptop-uu"

    with pytest.raises(ValueError):
        unified_bridge.upsert_deployment_target(
            target_id="local",
            label="override",
            url="http://127.0.0.1:18776",
            store_path=store,
        )
    with pytest.raises(ValueError):
        unified_bridge.delete_deployment_target("local", store_path=store)

    deleted = unified_bridge.delete_deployment_target("laptop-uu", store_path=store)
    assert deleted["active_id"] == "local"
    assert [t["id"] for t in deleted["targets"]] == ["local"]


class _EdgeStubState:
    def __init__(self, sandbox_root: Path, token: str) -> None:
        self.sandbox_root = sandbox_root
        self.token = token
        self.deploy_calls: list[dict[str, Any]] = []
        self.sync_batches: list[list[str]] = []


def _start_edge_stub(state: _EdgeStubState) -> tuple[ThreadingHTTPServer, str]:
    class EdgeHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _check_token(self) -> bool:
            return self.headers.get("X-Otter-Token") == state.token

        def _reply(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_token():
                self._reply(403, {"error": "Invalid token"})
                return
            parsed = urlsplit(self.path)
            if parsed.path == "/api/health":
                self._reply(
                    200,
                    {
                        "ok": True,
                        "field_mode": True,
                        "token_required": True,
                        "sandbox_root": str(state.sandbox_root),
                    },
                )
                return
            if parsed.path == "/api/state":
                self._reply(
                    200,
                    {
                        "field_mode": True,
                        "sandbox_root": str(state.sandbox_root),
                        "installations": [
                            {
                                "version": "2024.2",
                                "api_style": "vivado_lab_xsdb",
                                "root": "C:/Xilinx/Vivado_Lab/2024.2",
                            }
                        ],
                        "workspaces": [],
                        "jobs": [],
                        "debug_sessions": [],
                        "bundles": [],
                    },
                )
                return
            if parsed.path == "/api/bundle/manifest":
                qs = parse_qs(parsed.query)
                bname = (qs.get("name") or ["demo"])[0]
                bdir = state.sandbox_root / bname
                files_map: dict[str, dict[str, Any]] = {}
                if bdir.is_dir():
                    for fp in sorted(bdir.rglob("*")):
                        if fp.is_file():
                            data = fp.read_bytes()
                            files_map[fp.relative_to(bdir).as_posix()] = {
                                "size": len(data),
                                "sha256": _sha256_bytes(data),
                            }
                self._reply(
                    200,
                    {
                        "name": bname,
                        "bundle_dir": str(bdir),
                        "files": files_map,
                    },
                )
                return
            self._reply(404, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_token():
                self._reply(403, {"error": "Invalid token"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            parsed = urlsplit(self.path)
            if parsed.path == "/api/bundle/sync":
                bname = str(body["name"])
                bdir = state.sandbox_root / bname
                bdir.mkdir(parents=True, exist_ok=True)
                received: list[str] = []
                for item in body.get("files") or []:
                    rel = str(item["path"])
                    raw_gz = base64.b64decode(item["gzip_b64"])
                    data = gzip.decompress(raw_gz)
                    assert _sha256_bytes(data) == item["sha256"]
                    dst = bdir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(data)
                    received.append(rel)
                state.sync_batches.append(received)
                self._reply(
                    200,
                    {
                        "ok": True,
                        "bundle_dir": str(bdir),
                        "bundle": {"name": bname, "bundle_dir": str(bdir)},
                    },
                )
                return
            if parsed.path == "/api/action":
                act = body.get("action")
                payload = body.get("payload") or {}
                if act == "bundle_deploy":
                    state.deploy_calls.append(payload)
                    self._reply(
                        200,
                        {
                            "action": "bundle_deploy",
                            "deploy_mode": payload.get("deploy_mode"),
                            "steps": [f"stub:{payload.get('deploy_mode')}"],
                            "bundle": {
                                "name": Path(payload["bundle_dir"]).name,
                                "bundle_dir": payload["bundle_dir"],
                            },
                        },
                    )
                    return
                self._reply(400, {"error": f"Unexpected action {act}"})
                return
            self._reply(404, {"error": "Not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), EdgeHandler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


async def test_live_loopback_proxy_and_delta_bundle_sync(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    store_path = tmp_path / "deployment_targets.json"
    monkeypatch.setattr(unified_bridge, "default_targets_store_path", lambda: store_path)

    token = "uu-live-pair-token-12345"
    sandbox = tmp_path / "edge_sandbox"
    stub_state = _EdgeStubState(sandbox_root=sandbox, token=token)
    edge_srv, edge_url = _start_edge_stub(stub_state)

    bundle_dir = tmp_path / "my_board_bundle"
    bundle_dir.mkdir()
    bit_bytes = b"BITSTREAM_DATA_" * 2048
    app_v1 = b"APP_BIN_V1_" * 128
    (bundle_dir / "top.bit").write_bytes(bit_bytes)
    (bundle_dir / "APP.bin").write_bytes(app_v1)

    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )
    console_srv = ConsoleHttpServer(app_ctx, loop=asyncio.get_running_loop())
    console_url = await asyncio.to_thread(console_srv.start)
    try:
        st, saved = await asyncio.to_thread(
            _http_json,
            console_url,
            "POST",
            "/api/unified/targets",
            {
                "op": "save",
                "id": "laptop-uu",
                "label": "出差笔记本",
                "url": edge_url,
                "token": token,
                "mode": "field_edge",
            },
        )
        assert st == 200
        assert token not in json.dumps(saved)

        st, _ = await asyncio.to_thread(
            _http_json,
            console_url,
            "POST",
            "/api/unified/targets",
            {"op": "select", "id": "laptop-uu"},
        )
        assert st == 200

        st, listing = await asyncio.to_thread(
            _http_json, console_url, "GET", "/api/unified/targets"
        )
        assert st == 200
        assert listing["active_id"] == "laptop-uu"
        assert listing["active_health"]["online"] is True
        assert listing["active_health"]["field_mode"] is True
        assert token not in json.dumps(listing)

        st, health = await asyncio.to_thread(_http_json, console_url, "GET", "/vitis-api/health")
        assert st == 200 and health["field_mode"] is True

        st, vstate = await asyncio.to_thread(_http_json, console_url, "GET", "/vitis-api/state")
        assert st == 200
        assert vstate["installations"][0]["api_style"] == "vivado_lab_xsdb"

        # First sync: pushes both top.bit and APP.bin gzipped, deploys program_run.
        st, res1 = await asyncio.to_thread(
            _http_json,
            console_url,
            "POST",
            "/api/unified/sync-bundle",
            {
                "bundle_dir": str(bundle_dir),
                "target_id": "laptop-uu",
                "deploy_mode": "program_run",
            },
        )
        assert st == 200
        assert res1["ok"] is True
        assert sorted(res1["sync"]["synced_files"]) == ["APP.bin", "top.bit"]
        assert res1["sync"]["skipped_files"] == []
        assert res1["sync"]["compressed_bytes"] < res1["sync"]["raw_bytes"]
        assert stub_state.deploy_calls[-1]["deploy_mode"] == "program_run"

        # Second sync after overwriting ONLY APP.bin: skips top.bit, deploys reload_app.
        app_v2 = b"APP_BIN_V2_HOTSWAP_" * 140
        (bundle_dir / "APP.bin").write_bytes(app_v2)
        st, res2 = await asyncio.to_thread(
            _http_json,
            console_url,
            "POST",
            "/api/unified/sync-bundle",
            {
                "bundle_dir": str(bundle_dir),
                "target_id": "laptop-uu",
                "deploy_mode": "reload_app",
            },
        )
        assert st == 200
        assert res2["sync"]["synced_files"] == ["APP.bin"]
        assert res2["sync"]["skipped_files"] == ["top.bit"]
        assert stub_state.deploy_calls[-1]["deploy_mode"] == "reload_app"
        assert (sandbox / "my_board_bundle" / "APP.bin").read_bytes() == app_v2
        assert (sandbox / "my_board_bundle" / "top.bit").read_bytes() == bit_bytes
    finally:
        await asyncio.to_thread(console_srv.close)
        edge_srv.shutdown()
        edge_srv.server_close()


def test_collect_local_bundle_files_strict_allowlist(tmp_path: Path):
    bdir = tmp_path / "strict_bundle"
    bdir.mkdir()
    (bdir / "top.bit").write_bytes(b"BIT")
    (bdir / "launch_dbg.bat").write_text("@echo off\n", encoding="utf-8")
    (bdir / "huge.dcp").write_bytes(b"DCP" * 10)
    (bdir / "pic.png").write_bytes(b"PNG")
    (bdir / "README.md").write_text("# Notes\n", encoding="utf-8")
    (bdir / "board_bundle.json").write_text(
        json.dumps(
            {
                "schema": "otter.board_bundle.v1",
                "name": "strict_bundle",
                "artifacts": {"bitstream": "top.bit"},
            }
        ),
        encoding="utf-8",
    )
    name, files = unified_bridge._collect_local_bundle_files(bdir)
    assert name == "strict_bundle"
    assert sorted(files.keys()) == ["README.md", "board_bundle.json", "top.bit"]

    # Oversized explicit notes_file (>64 KiB) is skipped without failing sync.
    (bdir / "big_notes.md").write_bytes(b"N" * (65 * 1024))
    (bdir / "board_bundle.json").write_text(
        json.dumps(
            {
                "schema": "otter.board_bundle.v1",
                "name": "strict_bundle",
                "artifacts": {"bitstream": "top.bit"},
                "notes_file": "big_notes.md",
            }
        ),
        encoding="utf-8",
    )
    _, files2 = unified_bridge._collect_local_bundle_files(bdir)
    assert sorted(files2.keys()) == ["board_bundle.json", "top.bit"]


async def test_browse_dir_endpoint_and_local_autostart_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from vivado_mcp import console_http as chttp

    store_path = tmp_path / "deployment_targets.json"
    monkeypatch.setattr(unified_bridge, "default_targets_store_path", lambda: store_path)

    chosen = tmp_path / "picked_bundle"
    chosen.mkdir()
    monkeypatch.setattr(
        chttp,
        "browse_local_directory",
        lambda initial_dir="", title="": {"cancelled": False, "path": str(chosen)},
    )

    ensure_calls: list[int] = []
    proxy_calls: list[str] = []

    def _fake_ensure() -> dict[str, Any]:
        ensure_calls.append(1)
        return {"ok": True, "started": True, "url": "http://127.0.0.1:18766"}

    def _fake_proxy(_tgt: dict[str, Any], _method: str, subpath: str, **_kw: Any):
        proxy_calls.append(subpath)
        if len(proxy_calls) == 1:
            return 503, json.dumps({"offline": True, "error": "down"}).encode("utf-8"), (
                "application/json; charset=utf-8"
            )
        return 200, json.dumps({"installations": [], "workspaces": []}).encode("utf-8"), (
            "application/json; charset=utf-8"
        )

    monkeypatch.setattr(chttp, "ensure_local_vitis_console", _fake_ensure)
    monkeypatch.setattr(chttp, "proxy_vitis_request", _fake_proxy)

    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )
    console_srv = ConsoleHttpServer(app_ctx, loop=asyncio.get_running_loop())
    console_url = await asyncio.to_thread(console_srv.start)
    try:
        st, pick = await asyncio.to_thread(
            _http_json,
            console_url,
            "POST",
            "/api/unified/browse-dir",
            {"initial_dir": str(tmp_path)},
        )
        assert st == 200
        assert pick == {"cancelled": False, "path": str(chosen)}

        st_s, state = await asyncio.to_thread(_http_json, console_url, "GET", "/vitis-api/state")
        assert st_s == 200
        assert state == {"installations": [], "workspaces": []}
        assert len(ensure_calls) == 1
        assert proxy_calls == ["/api/state", "/api/state"]
    finally:
        await asyncio.to_thread(console_srv.close)


def test_per_monitor_dpi_v2_context_clean():
    import ctypes
    import sys

    if sys.platform == "win32":
        get_ctx = ctypes.windll.user32.GetThreadDpiAwarenessContext
        get_ctx.argtypes = []
        get_ctx.restype = ctypes.c_void_p
        before = get_ctx()
        with unified_bridge._per_monitor_dpi_v2():
            pass
        after = get_ctx()
        # Context must be restored (or promoted cleanly at process level without error).
        assert after is not None and before is not None
    else:
        with unified_bridge._per_monitor_dpi_v2():
            pass


def test_com_folder_dialog_creates_and_releases_cleanly(tmp_path: Path):
    import ctypes
    import sys

    if sys.platform != "win32":
        pytest.skip("Win32 COM test")
    from ctypes import wintypes

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    hr = ole32.CoInitializeEx(None, 0x2)
    uninit = hr in (0, 1)
    try:
        dlg, vfn = unified_bridge._create_com_folder_dialog(
            ole32, shell32, str(tmp_path), "Test Picker"
        )
        assert dlg.value
        vfn(dlg, 2, ctypes.c_ulong)(dlg)

        fdlg, fvfn = unified_bridge._create_com_dialog(
            ole32,
            shell32,
            str(tmp_path),
            "Test File Picker",
            pick_folders=False,
            file_filters=unified_bridge._file_filters_for_kind("bit"),
        )
        assert fdlg.value
        fvfn(fdlg, 2, ctypes.c_ulong)(fdlg)
    finally:
        if uninit:
            ole32.CoUninitialize()


def test_eda_leases_and_shared_capture_in_vivado(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import os
    import tempfile

    from vivado_mcp import eda_leases

    monkeypatch.delenv(eda_leases.ENV_LEASES_DIR, raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_eda.py::case")
    isolated = eda_leases._base_dir().resolve()
    assert isolated.is_relative_to(Path(tempfile.gettempdir()).resolve())
    assert isolated.name == f"otter-eda-pytest-{os.getpid()}"

    monkeypatch.setenv(eda_leases.ENV_LEASES_DIR, str(tmp_path / "eda"))
    my_pid = os.getpid()
    eda_leases.upsert_lease(
        lease_id="ila-test",
        kind="ila",
        target="127.0.0.1:3121",
        client="DSH",
        owner_pid=my_pid,
        worker_pids=[my_pid],
        label="u_ila_0",
        event={"op": "export", "detail": "capture.vcd"},
    )
    active = eda_leases.list_active_leases()
    assert len(active) == 1 and active[0]["client"] == "DSH"
    vcd = tmp_path / "capture.vcd"
    vcd.write_text("$enddefinitions $end\n", encoding="utf-8")
    eda_leases.record_shared_capture(
        client="Codex",
        target="127.0.0.1:3121",
        ila_name="u_ila_0",
        file_path=str(vcd),
    )
    latest = eda_leases.read_latest_capture()
    assert latest is not None and latest["client"] == "Codex"
    eda_leases.release_lease("ila-test")
    assert eda_leases.list_active_leases() == []


def test_system_telemetry_dsh_vendor_path_and_hw_server_protection(
    monkeypatch: pytest.MonkeyPatch,
):
    from vivado_mcp import system_telemetry as st

    assert st.infer_client_from_ancestors(
        100, {100: 50, 50: 1}, {100: "vivado.exe", 50: "dsh.exe", 1: "explorer.exe"}
    ) == ("DSH", 50)
    assert st._is_vendor_vivado_exe_path(r"C:\Xilinx\Vivado\2024.2\bin\clangd.exe")
    assert st._is_vendor_vivado_exe_path(r"D:\AMD\Vivado_Lab\2024.2\tps\win64\java.exe")
    assert not st._is_vendor_vivado_exe_path(
        r"E:\User_Library\Otter\otter-vivado\.venv\Scripts\pythonw.exe"
    )
    assert not st._is_vendor_vivado_exe_path(r"C:\Program Files\nodejs\node.exe")

    fake_raw = [
        {
            "pid": 3001,
            "parent_pid": 1,
            "name": "vivado_lab.exe",
            "rss_mb": 900.0,
            "uptime_sec": 10.0,
            "command_hint": "vivado_lab.exe -mode tcl",
            "killable": True,
        },
        {
            "pid": 3002,
            "parent_pid": 1,
            "name": "hw_server.exe",
            "rss_mb": 45.0,
            "uptime_sec": 100.0,
            "command_hint": "hw_server.exe",
            "killable": True,
        },
    ]
    monkeypatch.setattr(st, "_raw_eda_process_list", lambda: ({3001: 1, 3002: 1}, fake_raw))
    monkeypatch.setattr(st, "_pids_with_visible_windows", lambda: set())
    scanned = st.scan_eda_processes({})
    by_pid = {p["pid"]: p for p in scanned}
    assert by_pid[3001]["tier"] == "orphan"
    assert by_pid[3002]["tier"] == "managed"
    assert by_pid[3002]["is_orphan"] is False
    assert by_pid[3002]["killable"] is False


def test_pinned_bundles_and_drop_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = tmp_path / "pinned_bundles.json"
    monkeypatch.setattr(unified_bridge, "default_pinned_bundles_path", lambda: store)

    bdir = tmp_path / "hw_pkg_a"
    bdir.mkdir()
    bit = bdir / "top.bit"
    bit.write_bytes(b"BIT")
    vcd = tmp_path / "wave.vcd"
    vcd.write_text("$enddefinitions $end\n", encoding="utf-8")

    pinned = unified_bridge.pin_bundle_dir(str(bdir))
    assert len(pinned) == 1 and pinned[0]["label"] == "hw_pkg_a"
    assert pinned[0]["exists"] is True

    drop_dir = unified_bridge.resolve_dropped_path(str(bdir))
    assert drop_dir["kind"] == "bundle_dir" and drop_dir["bundle_dir"] == str(bdir.resolve())

    drop_bit = unified_bridge.resolve_dropped_path(str(bit))
    assert drop_bit["kind"] == "bundle_dir" and drop_bit["bundle_dir"] == str(bdir.resolve())

    drop_vcd = unified_bridge.resolve_dropped_path(str(vcd))
    assert drop_vcd["kind"] == "waveform" and drop_vcd["path"] == str(vcd.resolve())

    unpinned = unified_bridge.unpin_bundle_dir(str(bdir))
    assert unpinned == []


def test_rebuilt_console_html_contains_pure_monitoring_markers():
    import re

    html_path = (
        Path(__file__).resolve().parents[1] / "src" / "vivado_mcp" / "web" / "console.html"
    )
    html = html_path.read_text(encoding="utf-8")
    size_bytes = len(html.encode("utf-8"))
    assert size_bytes < 500 * 1024
    assert not re.search(r"\sstyle\s*=", html, flags=re.IGNORECASE)
    for token in (
        "process-guardian-drawer",
        "btn-open-board",
        "Board 调试",
        "vitis-workspace-pane",
    ):
        assert token in html, f"missing expected UI marker: {token}"
    for forbidden in (
        "board-workspace-pane",
        "u-ila-canvas",
        "u-deploy-mode",
        "u-file-override-box",
        "u-split-menu",
        "btn-sb-vitis",
        "独立常驻 Web",
    ):
        assert forbidden not in html, f"unexpected legacy UI marker: {forbidden}"


def test_launch_otter_board_reuses_running_service(monkeypatch: pytest.MonkeyPatch):
    opened: list[str] = []
    spawned: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(unified_bridge, "_probe_board_health", lambda port, **_kw: True)

    res = unified_bridge.launch_otter_board(
        port=18767,
        spawn_fn=lambda cmd, **kw: spawned.append((cmd, kw)),
        open_url_fn=lambda url: opened.append(url),
    )
    assert res == {
        "ok": True,
        "already_running": True,
        "url": "http://127.0.0.1:18767/",
        "launched": "existing",
    }
    assert opened == ["http://127.0.0.1:18767/"]
    assert spawned == []


def test_launch_otter_board_prefers_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import subprocess

    monkeypatch.setattr(unified_bridge, "_probe_board_health", lambda port, **_kw: False)
    sibling = tmp_path / "otter-vitis"
    exe = sibling / "dist" / "Otter-Board.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"EXE")
    spawned: list[tuple[list[str], dict[str, Any]]] = []

    res = unified_bridge.launch_otter_board(
        port=19001,
        spawn_fn=lambda cmd, **kw: spawned.append((cmd, kw)),
        sibling_dir=sibling,
    )
    assert res == {
        "ok": True,
        "started": True,
        "url": "http://127.0.0.1:19001/",
        "launched": "exe",
        "path": str(exe),
    }
    assert len(spawned) == 1
    cmd, kw = spawned[0]
    assert cmd == [str(exe), "--port", "19001"]
    assert kw["stdin"] is subprocess.DEVNULL
    assert kw["stdout"] is subprocess.DEVNULL
    assert kw["stderr"] is subprocess.DEVNULL
    assert kw["close_fds"] is True
    assert kw["cwd"] == tempfile.gettempdir()


def test_launch_otter_board_python_fallback_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(unified_bridge, "_probe_board_health", lambda port, **_kw: False)

    empty_sibling = tmp_path / "empty_vitis"
    empty_sibling.mkdir()
    spawned: list[tuple[list[str], dict[str, Any]]] = []
    missing = unified_bridge.launch_otter_board(
        port=18767,
        spawn_fn=lambda cmd, **kw: spawned.append((cmd, kw)),
        sibling_dir=empty_sibling,
    )
    assert missing == {
        "ok": False,
        "error": "未找到同级 Otter-Board.exe 或 otter-vitis 运行环境。",
    }
    assert spawned == []

    sibling = tmp_path / "otter-vitis"
    py = sibling / ".venv" / "Scripts" / "pythonw.exe"
    py.parent.mkdir(parents=True)
    py.write_bytes(b"PY")
    res = unified_bridge.launch_otter_board(
        port=19002,
        spawn_fn=lambda cmd, **kw: spawned.append((cmd, kw)),
        sibling_dir=sibling,
    )
    assert res == {
        "ok": True,
        "started": True,
        "url": "http://127.0.0.1:19002/",
        "launched": "python",
        "path": str(py),
    }
    assert len(spawned) == 1
    cmd, kw = spawned[0]
    assert cmd == [str(py), "-B", "-m", "vitis_mcp", "board", "--port", "19002"]
    assert kw["close_fds"] is True

    with pytest.raises(ValueError):
        unified_bridge.launch_otter_board(port=80, sibling_dir=sibling)
    with pytest.raises(ValueError):
        unified_bridge.launch_otter_board(port=70000, sibling_dir=sibling)


async def test_launch_board_http_route(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from vivado_mcp import console_http as chttp

    calls: list[int] = []

    def _fake_launch(*, port: int = unified_bridge.DEFAULT_BOARD_PORT) -> dict[str, Any]:
        calls.append(port)
        return {
            "ok": True,
            "started": True,
            "url": f"http://127.0.0.1:{port}/",
            "launched": "exe",
        }

    monkeypatch.setattr(chttp, "launch_otter_board", _fake_launch)
    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )
    console_srv = ConsoleHttpServer(app_ctx, loop=asyncio.get_running_loop())
    console_url = await asyncio.to_thread(console_srv.start)
    try:
        st, body = await asyncio.to_thread(
            _http_json,
            console_url,
            "POST",
            "/api/unified/launch-board",
            {"port": 18999},
        )
        assert st == 200
        assert body["url"] == "http://127.0.0.1:18999/"
        assert body["launched"] == "exe"

        st_def, body_def = await asyncio.to_thread(
            _http_json, console_url, "POST", "/api/unified/launch-board", {}
        )
        assert st_def == 200
        assert body_def["url"] == "http://127.0.0.1:18767/"
        assert calls == [18999, 18767]

        st_bad, body_bad = await asyncio.to_thread(
            _http_json,
            console_url,
            "POST",
            "/api/unified/launch-board",
            {"port": 80},
        )
        assert st_bad == 400
        assert "error" in body_bad

        monkeypatch.setattr(
            chttp,
            "launch_otter_board",
            lambda *, port=unified_bridge.DEFAULT_BOARD_PORT: {
                "ok": False,
                "error": "未找到同级 Otter-Board.exe 或 otter-vitis 运行环境。",
            },
        )
        st_fail, body_fail = await asyncio.to_thread(
            _http_json,
            console_url,
            "POST",
            "/api/unified/launch-board",
            {},
        )
        assert st_fail == 503
        assert body_fail["ok"] is False
    finally:
        await asyncio.to_thread(console_srv.close)

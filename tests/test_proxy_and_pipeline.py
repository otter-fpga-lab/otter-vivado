"""Tests for thin MCP proxy shell, client attribution, util_parser *, .runs backfill,
Vivado flow pipeline, and Console HTTP HTML hot-reload."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

from vivado_mcp import batch_jobs, shared_registry, system_telemetry
from vivado_mcp.analysis.util_parser import parse_utilization
from vivado_mcp.build_eta import compute_build_eta
from vivado_mcp.build_pipeline import compute_build_pipeline
from vivado_mcp.console_http import ConsoleHttpServer
from vivado_mcp.mcp_proxy import (
    ENV_LOADED_FP,
    ENV_PROXY_PID,
    ENV_PROXY_RELOAD_FILE,
    ENV_WATCH_ROOT,
    get_backend_reload_status,
    request_backend_reload,
)
from vivado_mcp.server import AppContext
from vivado_mcp.vivado.session_manager import SessionManager

# ---------------------------------------------------------------------------
# 1. Thin stdio MCP proxy shell (real subprocess + real pipes)
# ---------------------------------------------------------------------------

_FAKE_WORKER_SRC = textwrap.dedent(
    """
    import importlib
    import json
    import os
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(os.environ["FAKE_WATCH_DIR"])))
    import version_mod  # noqa: E402

    state_file = os.environ.get("OTTER_MCP_PROXY_STATE_FILE", "")
    busy_flag = Path(os.environ["FAKE_BUSY_FLAG"])

    def write_state():
        if not state_file:
            return
        busy = busy_flag.is_file()
        p = Path(state_file)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({
                "pid": os.getpid(),
                "gen": os.environ.get("OTTER_MCP_WORKER_GEN", ""),
                "busy": busy,
                "busy_reason": "active build" if busy else "",
            }),
            encoding="utf-8",
        )
        os.replace(tmp, p)

    write_state()
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        write_state()
        method = msg.get("method")
        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "serverInfo": {"name": "fake"},
                },
            }
            sys.stdout.write(json.dumps(resp) + "\\n")
            sys.stdout.flush()
        elif method == "notifications/initialized":
            continue
        elif method == "tools/call":
            write_state()
            resp = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {"pid": os.getpid(), "ver": version_mod.VER},
            }
            sys.stdout.write(json.dumps(resp) + "\\n")
            sys.stdout.flush()
    """
).lstrip()


def _run_proxy_harness(tmp_path: Path, script_body: str) -> dict:
    watch_dir = tmp_path / "pkg"
    watch_dir.mkdir()
    (watch_dir / "version_mod.py").write_text('VER = "v1"\n', encoding="utf-8")
    worker_py = tmp_path / "fake_worker.py"
    worker_py.write_text(_FAKE_WORKER_SRC, encoding="utf-8")
    busy_flag = tmp_path / "busy.flag"

    harness = tmp_path / "harness.py"
    harness.write_text(script_body, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    proc = subprocess.run(
        [sys.executable, "-B", str(harness), str(watch_dir), str(worker_py), str(busy_flag)],
        capture_output=True,
        text=True,
        timeout=25,
        env=env,
    )
    assert proc.returncode == 0, f"harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_stdio_proxy_hot_reload_busy_guard_and_eof_cleanup(tmp_path: Path):
    harness_code = textwrap.dedent(
        """
        import json, os, subprocess, sys, time
        from pathlib import Path

        watch_dir, worker_py, busy_flag = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
        state_dir = watch_dir.parent / "proxy_state"
        proxy_runner = watch_dir.parent / "run_proxy.py"
        proxy_runner.write_text(
            "import sys\\n"
            "from pathlib import Path\\n"
            "from vivado_mcp.mcp_proxy import StdioMcpProxy\\n"
            "p = StdioMcpProxy([sys.executable, '-B', sys.argv[2]], "
            "watch_root=Path(sys.argv[1]), state_dir=Path(sys.argv[4]), "
            "debounce_sec=0.1, poll_interval_sec=0.05, "
            "extra_env={'FAKE_WATCH_DIR': sys.argv[1], 'FAKE_BUSY_FLAG': sys.argv[3]})\\n"
            "sys.exit(p.run())\\n",
            encoding="utf-8",
        )

        cmd = [
            sys.executable,
            "-B",
            str(proxy_runner),
            str(watch_dir),
            str(worker_py),
            str(busy_flag),
            str(state_dir),
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

        def send(obj):
            proc.stdin.write(json.dumps(obj) + "\\n")
            proc.stdin.flush()

        def recv_until_id(req_id, notifs):
            while True:
                line = proc.stdout.readline()
                assert line, "unexpected EOF"
                msg = json.loads(line)
                if "id" not in msg:
                    notifs.append(msg.get("method"))
                    continue
                if msg["id"] == req_id:
                    return msg

        notifs = []
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        init_r = recv_until_id(1, notifs)
        assert "result" in init_r
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        # 1. Initial call -> v1
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ping"}})
        r1 = recv_until_id(2, notifs)["result"]

        # 2. Mark worker busy, edit source -> MUST NOT swap while busy!
        busy_flag.write_text("1", encoding="utf-8")
        send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ping"}})
        r_busy_pre = recv_until_id(3, notifs)["result"]
        time.sleep(0.05)
        (watch_dir / "version_mod.py").write_text('VER = "v2"\\n', encoding="utf-8")
        time.sleep(0.35)
        send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "ping"}})
        r_busy_post = recv_until_id(4, notifs)["result"]

        # 3. Clear busy flag -> refresh state -> proxy auto-swaps to v2 and emits list_changed!
        busy_flag.unlink()
        send({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "ping"}})
        _ = recv_until_id(5, notifs)
        deadline = time.time() + 5.0
        r2 = None
        while time.time() < deadline:
            time.sleep(0.15)
            send({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "ping"}})
            cand = recv_until_id(6, notifs)["result"]
            if cand["ver"] == "v2":
                r2 = cand
                break

        # 4. Close host stdin -> proxy + worker exit cleanly, temp IPC files removed
        proc.stdin.close()
        rc = proc.wait(timeout=8)
        leftover = list(state_dir.glob("proxy_*"))
        print(json.dumps({
            "r1": r1,
            "r_busy_pre": r_busy_pre,
            "r_busy_post": r_busy_post,
            "r2": r2,
            "notifs": notifs,
            "rc": rc,
            "leftover": [p.name for p in leftover],
        }))
        """
    ).lstrip()

    res = _run_proxy_harness(tmp_path, harness_code)
    assert res["r1"]["ver"] == "v1"
    # While busy, worker PID & version MUST remain unchanged
    assert res["r_busy_post"]["pid"] == res["r1"]["pid"]
    assert res["r_busy_post"]["ver"] == "v1"
    # Once idle, proxy swapped to fresh worker with v2 & emitted notifications
    assert res["r2"] is not None
    assert res["r2"]["ver"] == "v2"
    assert res["r2"]["pid"] != res["r1"]["pid"]
    assert "notifications/tools/list_changed" in res["notifs"]
    assert "notifications/resources/list_changed" in res["notifs"]
    assert res["rc"] == 0
    assert res["leftover"] == []


def test_backend_reload_status_and_request_helpers(monkeypatch, tmp_path: Path):
    watch = tmp_path / "pkg"
    watch.mkdir()
    (watch / "a.py").write_text("x = 1\n", encoding="utf-8")
    reload_file = tmp_path / "reload.flag"
    monkeypatch.setenv(ENV_PROXY_PID, "99999")
    monkeypatch.setenv(ENV_PROXY_RELOAD_FILE, str(reload_file))
    monkeypatch.setenv(ENV_WATCH_ROOT, str(watch))
    monkeypatch.setenv(ENV_LOADED_FP, "1:1")

    st = get_backend_reload_status(busy=False, watch_root=watch)
    assert st["proxy_managed"] is True
    assert st["code_stale"] is True
    assert st["can_reload_now"] is True

    # Busy defers reload
    deferred = request_backend_reload(busy=True, busy_reason="运行中构建 1 个")
    assert deferred["requested"] is False
    assert deferred["deferred"] is True
    assert not reload_file.exists()

    # Idle writes reload flag
    ok = request_backend_reload(busy=False)
    assert ok["requested"] is True
    assert reload_file.is_file()


# ---------------------------------------------------------------------------
# 2. Client source attribution (CodeBuddy / WorkBuddy / Antigravity)
# ---------------------------------------------------------------------------

def test_detect_client_source_distinguishes_codebuddy_and_workbuddy(monkeypatch):
    prefixes = (
        "CODEX_",
        "CLAUDE",
        "CODEBUDDY_",
        "WORKBUDDY_",
        "CURSOR_",
        "ANTIGRAVITY_",
        "CODING_COPILOT_",
    )
    for key in list(os.environ):
        if any(key.upper().startswith(p) for p in prefixes):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(shared_registry, "_ancestor_process_names", lambda: [])

    # CodeBuddy injects BOTH CODEBUDDY_PLUGIN_ROOT and compatibility CLAUDE_PLUGIN_ROOT
    shared_registry.detect_client_source.cache_clear()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", r"C:\Users\u\.codebuddy\plugins\otter-vivado")
    monkeypatch.setenv("CODEBUDDY_PLUGIN_ROOT", r"C:\Users\u\.codebuddy\plugins\otter-vivado")
    assert shared_registry.detect_client_source() == "CodeBuddy"

    # WorkBuddy injects .workbuddy path + CLAUDE_PLUGIN_ROOT
    shared_registry.detect_client_source.cache_clear()
    monkeypatch.delenv("CODEBUDDY_PLUGIN_ROOT")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", r"C:\Users\u\.workbuddy\plugins\otter-vivado")
    assert shared_registry.detect_client_source() == "WorkBuddy"

    # Ancestor agy.exe -> Antigravity
    shared_registry.detect_client_source.cache_clear()
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT")
    monkeypatch.setattr(
        shared_registry, "_ancestor_process_names", lambda: ["python.exe", "agy.exe"]
    )
    assert shared_registry.detect_client_source() == "Antigravity"
    shared_registry.detect_client_source.cache_clear()


def test_system_telemetry_ancestor_recognizes_codebuddy_workbuddy_agy():
    pmap = {100: 50, 50: 10}
    assert system_telemetry.infer_client_from_ancestors(
        100, pmap, {50: "node.exe", 10: "CodeBuddy.exe"}
    ) == ("CodeBuddy", 10)
    assert system_telemetry.infer_client_from_ancestors(
        100, pmap, {50: "node.exe", 10: "WorkBuddy.exe"}
    ) == ("WorkBuddy", 10)
    assert system_telemetry.infer_client_from_ancestors(
        100, pmap, {50: "python.exe", 10: "agy.exe"}
    ) == ("Antigravity", 10)
    cb_cmd = (
        r"node.exe C:\Users\u\.vscode\extensions"
        r"\tencent-cloud.coding-copilot-1.0\dist\server.js"
    )
    assert system_telemetry._match_ai_client_cmdline(cb_cmd) == "CodeBuddy"


# ---------------------------------------------------------------------------
# 3. Utilization parser (Vivado 2024.2 footnote asterisk & <0.01)
# ---------------------------------------------------------------------------

def test_util_parser_handles_vivado_2024_asterisk_and_lt_percent():
    raw = textwrap.dedent(
        """
        +-------------------------+------+-------+------------+-----------+-------+
        |        Site Type        | Used | Fixed | Prohibited | Available | Util% |
        +-------------------------+------+-------+------------+-----------+-------+
        | Slice LUTs*             | 12120|     0 |          0 |    203800 |  5.95 |
        |   LUT as Logic          | 11900|     0 |          0 |    203800 |  5.84 |
        |   LUT as Memory         |   220|     0 |          0 |     64000 |  0.34 |
        | Slice Registers         | 14324|     0 |          0 |    407600 |  3.51 |
        | Block RAM Tile          |     6|     0 |          0 |       445 |  1.35 |
        | DSPs                    |    31|     0 |          0 |       840 |  3.69 |
        | BUFGCTRL                |     1|     0 |          0 |        32 | <0.01 |
        +-------------------------+------+-------+------------+-----------+-------+
        """
    )
    rep = parse_utilization(raw)
    assert rep.parse_error == ""
    lut = rep.get("Slice LUTs")
    assert lut is not None and lut.used == 12120 and lut.available == 203800 and lut.percent == 5.95
    ff = rep.get("Slice Registers")
    assert ff is not None and ff.used == 14324
    bufg = rep.get("BUFGCTRL")
    assert bufg is not None and bufg.percent == 0.01


# ---------------------------------------------------------------------------
# 4. Batch .runs backfill & Vivado Flow Pipeline
# ---------------------------------------------------------------------------

def _make_sample_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    proj_dir = tmp_path / "PRJ_DEMO"
    proj_dir.mkdir()
    xpr = proj_dir / "PRJ_DEMO.xpr"
    xpr.write_text("<Project></Project>", encoding="utf-8")
    runs = proj_dir / "PRJ_DEMO.runs"
    synth_dir = runs / "synth_1"
    ooc_done = runs / "ip_clk_synth_1"
    synth_dir.mkdir(parents=True)
    ooc_done.mkdir(parents=True)

    (ooc_done / ".vivado.begin.rst").write_text("b", encoding="utf-8")
    (ooc_done / ".vivado.end.rst").write_text("e", encoding="utf-8")

    (synth_dir / ".vivado.begin.rst").write_text("b", encoding="utf-8")
    (synth_dir / ".vivado.end.rst").write_text("e", encoding="utf-8")
    (synth_dir / "runme.log").write_text(
        textwrap.dedent(
            """
            Command: synth_design -top DEMO_TOP -part xc7k325tffg676-2
            Starting RTL Elaboration : Time (s): cpu = 00:00:01 ; elapsed = 00:00:02 .
            Finished RTL Elaboration : Time (s): cpu = 00:00:04 ; elapsed = 00:00:05 .
            Start RTL Optimization : Time (s): cpu = 00:00:05 ; elapsed = 00:00:06 .
            Finished RTL Optimization : Time (s): cpu = 00:00:20 ; elapsed = 00:00:25 .
            Start Technology Mapping : Time (s): cpu = 00:00:21 ; elapsed = 00:00:26 .
            Finished Technology Mapping : Time (s): cpu = 00:00:35 ; elapsed = 00:00:40 .
            Start IO Insertion : Time (s): cpu = 00:00:36 ; elapsed = 00:00:41 .
            Finished IO Insertion : Time (s): cpu = 00:00:40 ; elapsed = 00:00:45 .
            Start Writing Synthesis Report : Time (s): cpu = 00:00:41 ; elapsed = 00:00:46 .
            Finished Writing Synthesis Report : Time (s): cpu = 00:00:45 ; elapsed = 00:00:50 .
            synth_design: Time (s): cpu = 00:00:45 ; elapsed = 00:00:52 .
            synth_design completed successfully
            INFO: [Common 17-206] Exiting Vivado
            """
        ),
        encoding="utf-8",
    )
    (synth_dir / "DEMO_TOP_utilization_synth.rpt").write_text(
        textwrap.dedent(
            """
            | Design       : DEMO_TOP
            | Device       : xc7k325tffg676-2
            +-------------------------+------+-------+------------+-----------+-------+
            |        Site Type        | Used | Fixed | Prohibited | Available | Util% |
            +-------------------------+------+-------+------------+-----------+-------+
            | Slice LUTs*             | 12120|     0 |          0 |    203800 |  5.95 |
            | Slice Registers         | 14324|     0 |          0 |    407600 |  3.51 |
            | Block RAM Tile          |     6|     0 |          0 |       445 |  1.35 |
            | DSPs                    |    31|     0 |          0 |       840 |  3.69 |
            +-------------------------+------+-------+------------+-----------+-------+
            """
        ),
        encoding="utf-8",
    )
    return proj_dir, runs, synth_dir


def test_batch_job_runs_backfill_and_synth_only_pipeline(tmp_path: Path):
    proj_dir, runs_dir, synth_dir = _make_sample_project(tmp_path)
    job_out = tmp_path / "job_out"
    job_out.mkdir()
    vivado_log = job_out / "vivado.log"
    vivado_log.write_text(
        f"open_project {proj_dir / 'PRJ_DEMO.xpr'}\nlaunch_runs synth_1\n",
        encoding="utf-8",
    )

    now = time.time()
    job_dict = {
        "job_id": "20261207_120000_tcl_test",
        "kind": "batch_tcl",
        "status": "completed",
        "started_at": now - 60.0,
        "finished_at": now + 5.0,
        "elapsed_sec": 55.0,
        "top": "",
        "part": "",
        "project": "",
        "tcl_path": "",
        "tcl_args": ["-synth_only", "1"],
        "output_dir": str(job_out),
        "log_path": str(vivado_log),
        "cwd": str(proj_dir),
        "timing": {"wns_ns": None, "tns_ns": None, "whs_ns": None, "ths_ns": None, "met": None},
        "utilization": {"lut": None, "ff": None, "bram": None, "dsp": None, "uram": None},
        "utilization_source": "",
        "diagnostics": {
            "errors": 0,
            "critical_warnings": 0,
            "warnings": 0,
            "all_issues": [],
            "top_issues": [],
        },
        "reports": [{"name": "vivado.log", "path": str(vivado_log), "kind": "log", "size": 50}],
    }

    batch_jobs.enrich_batch_job_from_runs(job_dict)
    assert job_dict["project"] == "PRJ_DEMO"
    assert job_dict["top"] == "DEMO_TOP"
    assert job_dict["part"] == "xc7k325tffg676-2"
    assert job_dict["utilization"]["lut"]["used"] == 12120
    assert job_dict["utilization"]["ff"]["used"] == 14324
    assert job_dict["utilization"]["bram"]["used"] == 6
    assert job_dict["utilization"]["dsp"]["used"] == 31
    assert any("DEMO_TOP_utilization_synth.rpt" in r["name"] for r in job_dict["reports"])

    eta = compute_build_eta(
        status="completed",
        project=job_dict["project"],
        top=job_dict["top"],
        part=job_dict["part"],
        xpr_path=job_dict["xpr_path"],
        runs_dir=job_dict["runs_dir"],
        output_dir=job_dict["output_dir"],
        log_path=job_dict["log_path"],
        started_at=job_dict["started_at"],
        finished_at=job_dict["finished_at"],
        record_history=False,
    )
    assert eta is not None
    job_dict["eta"] = eta

    pipe = compute_build_pipeline(job_dict, source="batch_job")
    assert pipe is not None
    assert pipe["headline"] == "已完成：顶层综合 (synth_1)"
    assert "未运行" in pipe["detail"]
    stage_map = {s["id"]: s for s in pipe["stages"]}
    assert stage_map["project"]["state"] == "done"
    assert stage_map["ip_ooc"]["state"] == "done"
    assert stage_map["synth"]["state"] == "done"
    assert stage_map["impl"]["state"] == "not_run"
    assert stage_map["bitstream"]["state"] == "not_run"
    assert all(s["state"] == "done" for s in pipe["active_substeps"])
    assert pipe["problem"] is None


def test_pipeline_failed_project_stage_ignores_stale_cached_ooc(tmp_path: Path):
    proj_dir, runs_dir, _ = _make_sample_project(tmp_path)
    # Age existing synth_1 and ooc runs into the past
    old_t = time.time() - 7200.0
    for p in runs_dir.rglob("*"):
        if p.is_file():
            os.utime(p, (old_t, old_t))

    job_out = tmp_path / "fail_job"
    job_out.mkdir()
    fail_log = job_out / "vivado.log"
    fail_log.write_text(
        f"open_project {proj_dir / 'PRJ_DEMO.xpr'}\n"
        "ERROR: [Common 17-170] Unknown option '-mon_dir'\n",
        encoding="utf-8",
    )
    now = time.time()
    job_dict = {
        "job_id": "20261207_141800_tcl_fail",
        "kind": "batch_tcl",
        "status": "failed",
        "started_at": now - 5.0,
        "finished_at": now,
        "elapsed_sec": 5.0,
        "output_dir": str(job_out),
        "log_path": str(fail_log),
        "cwd": str(proj_dir),
        "diagnostics": {
            "errors": 1,
            "critical_warnings": 0,
            "all_issues": [
                {"severity": "ERROR", "id": "Common 17-170", "message": "Unknown option '-mon_dir'"}
            ],
        },
    }
    pipe = compute_build_pipeline(job_dict, source="batch_job")
    assert pipe is not None
    stage_map = {s["id"]: s for s in pipe["stages"]}
    assert stage_map["project"]["state"] == "failed"
    assert stage_map["ip_ooc"]["state"] == "not_run"
    assert stage_map["synth"]["state"] == "not_run"
    assert pipe["problem"] is not None
    assert pipe["problem"]["stage_id"] == "project"
    assert pipe["problem"]["code"] == "Common 17-170"


# ---------------------------------------------------------------------------
# 5. Console HTTP GET / dynamic HTML hot-reload
# ---------------------------------------------------------------------------

def test_console_http_hot_reloads_html_on_every_get(monkeypatch, tmp_path: Path):
    html_file = tmp_path / "console.html"
    html_file.write_text(
        "<html><head><style>body{}</style></head><body>V1<script>1;</script></body></html>",
        encoding="utf-8",
    )
    monkeypatch.setenv("VIVADO_CONSOLE_APP_HTML", str(html_file))

    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )
    srv = ConsoleHttpServer(app_ctx, port=0)
    url = srv.start()
    try:
        parsed = urlsplit(url)
        conn = HTTPConnection("127.0.0.1", parsed.port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{parsed.port}"})
        r1 = conn.getresponse()
        body1 = r1.read().decode("utf-8")
        csp1 = r1.getheader("Content-Security-Policy")
        conn.close()
        assert r1.status == 200 and "V1" in body1

        # Update HTML on disk without restarting ConsoleHttpServer
        html_file.write_text(
            "<html><head><style>body{}</style></head><body>V2_HOT<script>2;</script></body></html>",
            encoding="utf-8",
        )
        conn2 = HTTPConnection("127.0.0.1", parsed.port, timeout=5)
        conn2.request("GET", "/", headers={"Host": f"127.0.0.1:{parsed.port}"})
        r2 = conn2.getresponse()
        body2 = r2.read().decode("utf-8")
        csp2 = r2.getheader("Content-Security-Policy")
        conn2.close()
        assert r2.status == 200 and "V2_HOT" in body2
        assert csp1 != csp2  # fresh per-request CSP nonce
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 6. MCP wait clamp, toolchain meta, remote_runs backfill, violating paths,
#    project context & open_folder guard
# ---------------------------------------------------------------------------

def test_mcp_wait_slice_clamp_and_env_override(monkeypatch):
    from vivado_mcp.tools.batch_tools import (
        DEFAULT_MAX_MCP_WAIT_SECONDS,
        ENV_MAX_MCP_WAIT_SEC,
        _clamp_mcp_wait_slice,
        get_max_mcp_wait_seconds,
    )

    monkeypatch.delenv(ENV_MAX_MCP_WAIT_SEC, raising=False)
    assert get_max_mcp_wait_seconds() == DEFAULT_MAX_MCP_WAIT_SECONDS == 45
    assert _clamp_mcp_wait_slice(1800) == (45, True)
    assert _clamp_mcp_wait_slice(None) == (45, True)
    assert _clamp_mcp_wait_slice(30) == (30, False)

    monkeypatch.setenv(ENV_MAX_MCP_WAIT_SEC, "25")
    assert get_max_mcp_wait_seconds() == 25
    assert _clamp_mcp_wait_slice(60) == (25, True)

    monkeypatch.setenv(ENV_MAX_MCP_WAIT_SEC, "0")
    assert get_max_mcp_wait_seconds() == 0
    assert _clamp_mcp_wait_slice(1800) == (1800, False)


def test_infer_toolchain_meta_amd_and_fudan_micro():
    amd_k7 = batch_jobs.infer_toolchain_meta(
        part="xc7k325tifbg676-2L", version="2024.2"
    )
    assert amd_k7["vendor"] == "AMD"
    assert amd_k7["family"] == "Kintex-7"
    assert amd_k7["display"] == "Vivado 2024.2"

    amd_k7_short = batch_jobs.infer_toolchain_meta(
        part="7k325ti-fbg676", version="2024.2"
    )
    assert amd_k7_short["family"] == "Kintex-7"

    amd_zu = batch_jobs.infer_toolchain_meta(
        part="xczu7ev-ffvc1156-2-i", version="2024.2"
    )
    assert amd_zu["family"] == "Zynq UltraScale+"

    fmsh = batch_jobs.infer_toolchain_meta(
        part="fmql45t900", version="2024.1", profile="fmsh_procise"
    )
    assert fmsh["vendor"] == "Fudan Micro"
    assert fmsh["vendor_zh"] == "复旦微"
    assert fmsh["tool"] == "Procise"
    assert fmsh["family"] == "FMQL SoC"


def test_extract_violating_paths_and_remote_run_backfill_and_project_context(tmp_path: Path):
    from vivado_mcp.analysis.violating_path_detector import (
        extract_violating_paths_from_timing_report,
    )

    proj_dir = tmp_path / "PRJ_TEST"
    runs_dir = proj_dir / "PRJ_TEST.runs"
    synth_dir = runs_dir / "synth_1"
    impl_dir = runs_dir / "impl_1"
    dl_dir = proj_dir / "Download"
    vitis_dir = proj_dir / "Vitis" / "APP_MAIN"
    for d in (synth_dir, impl_dir, dl_dir, vitis_dir):
        d.mkdir(parents=True)

    xpr = proj_dir / "PRJ_TEST.xpr"
    xpr.write_text(
        '<Project Version="7" Minor="68" Path="PRJ_TEST.xpr">'
        '<Configuration><Option Name="Part" Val="xc7k325tifbg676-2L"/></Configuration>'
        '<FileSets><FileSet Name="sources_1" Type="DesignSrcs">'
        '<Config><Option Name="TopModule" Val="TOP_TEST"/></Config>'
        '</FileSet></FileSets></Project>',
        encoding="utf-8",
    )
    (vitis_dir / "vitis-comp.json").write_text('{"type": "HOST"}', encoding="utf-8")

    # Synth & impl logs with elapsed timings
    (synth_dir / ".vivado.begin.rst").write_text("ok", encoding="utf-8")
    (synth_dir / ".vivado.end.rst").write_text("ok", encoding="utf-8")
    (synth_dir / "runme.log").write_text(
        "Vivado v2024.2 (64-bit)\n"
        "synth_design: Time (s): cpu = 00:00:50 ; elapsed = 00:01:05 .\n"
        "synth_design completed successfully\n",
        encoding="utf-8",
    )
    (impl_dir / ".vivado.begin.rst").write_text("ok", encoding="utf-8")
    (impl_dir / ".vivado.end.rst").write_text("ok", encoding="utf-8")
    (impl_dir / "runme.log").write_text(
        "Vivado v2024.2 (64-bit)\n"
        "opt_design: Time (s): cpu = 00:00:10 ; elapsed = 00:00:20 .\n"
        "place_design: Time (s): cpu = 00:00:30 ; elapsed = 00:00:40 .\n"
        "route_design: Time (s): cpu = 00:00:20 ; elapsed = 00:00:30 .\n"
        "write_bitstream: Time (s): cpu = 00:00:05 ; elapsed = 00:00:10 .\n"
        "write_bitstream completed successfully\n",
        encoding="utf-8",
    )
    (impl_dir / "TOP_TEST.bit").write_bytes(b"BIT")
    (impl_dir / "TOP_TEST.ltx").write_text("{}", encoding="utf-8")
    stale_dl_bit = dl_dir / "TOP_TEST.bit"
    stale_dl_bit.write_bytes(b"OLD_BIT")
    old_ts = time.time() - 3600.0
    os.utime(stale_dl_bit, (old_ts, old_ts))

    timing_rpt = impl_dir / "TOP_TEST_timing_summary_routed.rpt"
    timing_text = "\n".join(
        [
            "| Design       : TOP_TEST",
            "| Device       : 7k325ti-fbg676",
            "| Design State : Routed",
            "-" * 80,
            "| Design Timing Summary",
            "-" * 80,
            "    WNS(ns)      TNS(ns)  TNS Failing Endpoints  TNS Total Endpoints"
            "      WHS(ns)      THS(ns)  THS Failing Endpoints  THS Total Endpoints"
            "     WPWS(ns)     TPWS(ns)  TPWS Failing Endpoints  TPWS Total Endpoints",
            "    -------      -------  ---------------------  -------------------"
            "      -------      -------  ---------------------  -------------------"
            "     --------     --------  ----------------------  --------------------",
            "     -2.814      -14.200                      5                12000"
            "        0.062        0.000                      0                12000"
            "        1.200        0.000                       0                  4000",
            "",
            "Max Delay Paths",
            "-" * 80,
            "Slack (VIOLATED) :        -2.814ns  (required time - arrival time)",
            "  Source:                 u_tx/reg_a/C",
            "                            (rising edge-triggered cell FDRE clocked by clk_a"
            "  {rise@0.000ns fall@5.000ns period=10.000ns})",
            "  Destination:            u_rx/reg_b/D",
            "                            (rising edge-triggered cell FDRE clocked by clk_b"
            "  {rise@0.000ns fall@2.500ns period=5.000ns})",
            "  Data Path Delay:        5.100ns  (logic 1.000ns (19.6%)  route 4.100ns (80.4%))",
            "  Logic Levels:           4  (LUT4=4)",
            "  Clock Path Skew:        -0.020ns (DCD - SCD + CPR)",
        ]
    )
    timing_rpt.write_text(timing_text, encoding="utf-8")

    util_rpt = impl_dir / "TOP_TEST_utilization_placed.rpt"
    util_rpt.write_text(
        "| Site Type | Used | Fixed | Prohibited | Available | Util% |\n"
        "| Slice LUTs* | 40760 | 0 | 0 | 203800 | 20.00 |\n"
        "| Slice Registers | 50950 | 0 | 0 | 407600 | 12.50 |\n"
        "| Block RAM Tile | 44.5 | 0 | 0 | 445 | 10.00 |\n"
        "| DSPs | 42 | 0 | 0 | 840 | 5.00 |\n",
        encoding="utf-8",
    )

    vpaths = extract_violating_paths_from_timing_report(timing_text, max_paths=5)
    assert len(vpaths) == 1
    assert vpaths[0]["slack"] == -2.814
    assert vpaths[0]["pattern"] == "CDC"
    assert vpaths[0]["start_clock"] == "clk_a" and vpaths[0]["end_clock"] == "clk_b"

    # Remote run (GUI session with empty timing/util/part & 9h uptime) gets full backfill
    rr = {
        "entry_id": "gui_1",
        "session_id": "default",
        "mode": "gui",
        "status": "idle",
        "alive": False,
        "xpr_path": str(xpr),
        "elapsed_sec": 32562.0,
        "timing": {"wns": None, "parse_status": "missing"},
        "utilization": {"lut": None, "ff": None, "bram": None, "dsp": None},
    }
    batch_jobs.enrich_remote_run_from_runs(rr)
    assert rr["part"] == "xc7k325tifbg676-2L"
    assert rr["top"] == "TOP_TEST"
    assert rr["timing"]["wns"] == -2.814
    assert len(rr["timing"]["violating_paths"]) == 1
    assert rr["utilization"]["lut"]["used"] == 40760

    pipe = compute_build_pipeline(rr, source="remote_run")
    assert pipe is not None
    assert pipe["build_elapsed_sec"] == 165.0  # 65s synth + 100s impl
    impl_stage = next(s for s in pipe["stages"] if s["id"] == "impl")
    assert impl_stage["wns"] == -2.814
    assert "-2.814 ns" in impl_stage["detail"]

    # Job role classification
    role_build, _ = batch_jobs.classify_batch_job_role(
        {"kind": "batch_tcl", "tcl_path": "build_debug.tcl", "timing": {"wns": 0.9}}
    )
    role_aux, _ = batch_jobs.classify_batch_job_role(
        {"kind": "batch_tcl", "tcl_path": "probe_vio.tcl", "elapsed_sec": 11.2}
    )
    role_ooc, _ = batch_jobs.classify_batch_job_role({"kind": "ooc_synth"})
    assert (role_build, role_aux, role_ooc) == ("full_build", "aux_script", "ooc_synth")

    # Project context collects deliverables, flags stale Download/.bit, detects sibling Vitis
    pctx = batch_jobs.collect_project_context(xpr_path=xpr)
    assert pctx is not None
    assert pctx["sibling_vitis"]["style"] == "unified"
    dl_art = next(a for a in pctx["artifacts"] if a["location"] == "Download")
    impl_art = next(
        a for a in pctx["artifacts"] if a["location"] == "impl_1" and a["kind"] == "bit"
    )
    assert dl_art["stale"] is True
    assert impl_art["stale"] is False


def test_built_console_html_includes_project_workbench_features():
    html = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "vivado_mcp"
        / "web"
        / "console.html"
    ).read_text(encoding="utf-8")
    for token in (
        "我的工程",
        "单模块评估 (OOC)",
        "智能体操作记录",
        "最差违例路径",
        "交付产物 · Artifacts",
        "open_folder",
        "打开工程目录",
        "一键清理全部残留",
        "原计划目标",
        "Vitis 控制台",
        "orphan-alert-bar",
        "verdict-strip",
    ):
        assert token in html, f"missing workbench token {token!r} in console.html"
    assert "GUI 实时视图 (离线)" not in html


async def test_console_open_folder_enforces_whitelist_guard(tmp_path: Path):
    from vivado_mcp.tools.console_app_tools import execute_console_action

    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )
    try:
        # Outside path must be rejected
        import pytest

        with pytest.raises(ValueError, match="访问被拒绝"):
            await execute_console_action(app_ctx, action="open_folder", path=str(outside_dir))
    finally:
        await app_ctx.batch_jobs.close()


def test_canonical_part_naming_and_fudan_micro_datasheet_alignment(tmp_path: Path):
    assert (
        batch_jobs.canonicalize_part_name("7k325ti-fbg676", speed_grade="-2L")
        == "xc7k325tifbg676-2L"
    )
    assert (
        batch_jobs.canonicalize_part_name("zu7ev-ffvc1156", speed_grade="-2-e")
        == "xczu7ev-ffvc1156-2-e"
    )
    assert (
        batch_jobs.canonicalize_part_name("xc7k325t_fmk230tffg676-2")
        == "xc7k325t_fmk230tffg676-2"
    )
    assert batch_jobs.canonicalize_part_name("jfm7k325tffg900-2") == "jfm7k325tffg900-2"

    k7 = batch_jobs.parse_part_datasheet_info("xc7k325tifbg676-2L")
    assert (k7["chip"], k7["package"], k7["speed"]) == ("XC7K325TI", "FBG676", "-2L")

    fmk = batch_jobs.infer_toolchain_meta(
        part="xc7k325t_fmk230tffg676-2",
        version="2022.1",
        vivado_path="C:/Xilinx/Vivado/2022.1_fmk230t_fmk300t/bin/vivado.bat",
    )
    assert fmk["vendor"] == "Fudan Micro"
    assert fmk["tool"] == "Vivado (FMSH)"
    assert fmk["chip"] == "FMK230T (兼容 XC7K325T)"
    assert fmk["package"] == "FFG676"

    jfm = batch_jobs.parse_part_datasheet_info("jfm7k325tffg900-2")
    assert (jfm["chip"], jfm["package"], jfm["speed"]) == ("JFM7K325T", "FFG900", "-2")

    # Report header Device + Speed File must assemble canonical part
    rpt_dir = tmp_path / "ooc_rpt"
    rpt_dir.mkdir()
    (rpt_dir / "util.rpt").write_text(
        "| Tool Version : Vivado v.2024.2 (win64)\n"
        "| Design       : TOP_DEMO\n"
        "| Device       : 7k325ti-fbg676\n"
        "| Speed File   : -2L  PRODUCTION 1.23\n",
        encoding="utf-8",
    )
    parsed = batch_jobs.parse_directory_reports(rpt_dir)
    assert parsed["inferred_part"] == "xc7k325tifbg676-2L"


def test_vivado_proxy_state_dedup_and_console_html_upgrades(monkeypatch, tmp_path: Path):
    from vivado_mcp import mcp_proxy

    state_file = tmp_path / "proxy_state.json"
    monkeypatch.setenv(mcp_proxy.ENV_PROXY_STATE_FILE, str(state_file))
    monkeypatch.setenv(mcp_proxy.ENV_WORKER_GEN, "1")

    writes: list[Path] = []
    orig_write = mcp_proxy._atomic_write_json

    def spy_write(path: Path, payload: dict) -> None:
        writes.append(path)
        orig_write(path, payload)

    monkeypatch.setattr(mcp_proxy, "_atomic_write_json", spy_write)
    mcp_proxy.write_worker_proxy_state(busy=False, console_port=18765, force=True)
    mcp_proxy.write_worker_proxy_state(busy=False, console_port=18765)
    assert len(writes) == 1
    mcp_proxy.write_worker_proxy_state(busy=True, busy_reason="build", console_port=18765)
    assert len(writes) == 2

    html = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "vivado_mcp"
        / "web"
        / "console.html"
    ).read_text(encoding="utf-8")
    for tok in ("手册对照", "占整片", "仅看 ≥1%", "visibilitychange", "gui-live-banner"):
        assert tok in html, f"missing expected UI token {tok!r}"


def test_parse_tcl_intent_and_pipeline_planned_stages(tmp_path: Path):
    from vivado_mcp.build_pipeline import parse_tcl_intent

    full_tcl = tmp_path / "build_debug.tcl"
    full_tcl.write_text(
        "# full build\n"
        "open_project demo.xpr\n"
        "launch_runs impl_1 -to_step write_bitstream -jobs 8\n"
        "wait_on_run impl_1\n"
        "write_hw_platform -fixed -include_bit -force demo.xsa\n",
        encoding="utf-8",
    )
    intent_full = parse_tcl_intent(str(full_tcl))
    assert intent_full["target_stage"] == "bitstream"
    assert intent_full["has_xsa"] is True
    assert intent_full["planned_stages"] == ["project", "ip_ooc", "synth", "impl", "bitstream"]

    synth_tcl = tmp_path / "run_synth_only.tcl"
    synth_tcl.write_text(
        "open_project demo.xpr\n"
        "# launch_runs impl_1 -to_step write_bitstream\n"
        "launch_runs synth_1 -jobs 8\n"
        "wait_on_run synth_1\n",
        encoding="utf-8",
    )
    intent_synth = parse_tcl_intent(str(synth_tcl))
    assert intent_synth["target_stage"] == "synth"
    assert intent_synth["planned_stages"] == ["project", "ip_ooc", "synth"]

    proj_dir = tmp_path / "demo_proj"
    proj_dir.mkdir()
    xpr_file = proj_dir / "demo.xpr"
    xpr_file.write_text("<Project></Project>", encoding="utf-8")
    (proj_dir / "demo.runs").mkdir()

    bd_tcl = tmp_path / "rebuild_bd.tcl"
    bd_tcl.write_text(
        "open_project demo.xpr\n"
        "generate_target all [get_files design_1.bd]\n",
        encoding="utf-8",
    )
    bd_log = tmp_path / "vivado.log"
    bd_log.write_text("INFO: [Common 17-206] Exiting Vivado\n", encoding="utf-8")
    pipe_bd = compute_build_pipeline(
        {
            "status": "completed",
            "xpr_path": str(xpr_file),
            "tcl_path": str(bd_tcl),
            "log_path": str(bd_log),
        },
        source="batch_job",
    )
    assert pipe_bd is not None
    assert pipe_bd["intent"]["target_stage"] == "project"
    by_id = {st["id"]: st for st in pipe_bd["stages"]}
    assert by_id["project"]["planned"] is True
    assert by_id["synth"]["planned"] is False
    assert by_id["synth"]["detail"] == "本脚本不含"
    assert by_id["bitstream"]["planned"] is False
    assert by_id["bitstream"]["detail"] == "本脚本不含"


async def test_console_kill_all_orphans_protects_active_and_gui(monkeypatch, tmp_path: Path):
    from vivado_mcp.console_http import _ALLOWED_ACTIONS
    from vivado_mcp.tools import console_app_tools

    assert "kill_all_orphans" in _ALLOWED_ACTIONS

    fake_telemetry = {
        "host": {"ram_total_mb": 65536, "ram_used_mb": 30000, "ram_percent": 45.8},
        "eda_processes": [
            {
                "pid": 41001,
                "name": "vivado.exe",
                "client": "CLI/Orphan",
                "rss_mb": 1200.5,
                "is_orphan": True,
                "killable": True,
                "is_gui": False,
            },
            {
                "pid": 41002,
                "name": "vivado.exe",
                "client": "CodeBuddy",
                "rss_mb": 3400.0,
                "is_orphan": False,
                "killable": True,
                "is_gui": False,
            },
            {
                "pid": 41003,
                "name": "vivado.exe",
                "client": "Vivado GUI",
                "rss_mb": 2100.0,
                "is_orphan": False,
                "killable": False,
                "is_gui": True,
            },
        ],
        "orphan_count": 1,
    }
    killed_pids: list[int] = []

    monkeypatch.setattr(
        console_app_tools,
        "collect_system_telemetry",
        lambda *_a, **_kw: json.loads(json.dumps(fake_telemetry)),
    )
    monkeypatch.setattr(
        console_app_tools,
        "kill_eda_process",
        lambda pid: killed_pids.append(pid) or {"pid": pid, "ok": True, "alive_after": False},
    )

    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )
    try:
        msg, res = await console_app_tools.execute_console_action(
            app_ctx, action="kill_all_orphans"
        )
        assert killed_pids == [41001]
        assert len(res["killed"]) == 1
        assert res["reclaimed_mb"] == 1200.5
        assert "1" in msg
    finally:
        await app_ctx.batch_jobs.close()


async def test_standalone_console_mode_and_health_flag(monkeypatch, tmp_path: Path):
    from vivado_mcp.console_http import ENV_STANDALONE_CONSOLE, is_standalone_console_mode
    from vivado_mcp.tools.console_app_tools import collect_console_state

    monkeypatch.delenv(ENV_STANDALONE_CONSOLE, raising=False)
    assert is_standalone_console_mode() is False
    monkeypatch.setenv(ENV_STANDALONE_CONSOLE, "1")
    assert is_standalone_console_mode() is True

    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )
    srv = ConsoleHttpServer(app_ctx, port=0)
    try:
        url = srv.start()
        app_ctx.console_http = srv
        parsed = urlsplit(url)
        conn = HTTPConnection(parsed.hostname, parsed.port, timeout=3)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        assert resp.status == 200
        assert body["standalone"] is True

        state, _, _ = await collect_console_state(app_ctx)
        assert state["local_web"]["standalone"] is True
        assert state["backend_status"]["standalone"] is True
    finally:
        srv.close()
        await app_ctx.batch_jobs.close()


async def test_vivado_inline_build_card_goal_watch_cmd_and_deep_links(monkeypatch, tmp_path: Path):
    from types import SimpleNamespace

    from mcp.server.mcpserver import Context

    from vivado_mcp.server import mcp
    from vivado_mcp.tools import batch_tools
    from vivado_mcp.tools.console_app_tools import BUILD_CARD_URI, read_build_card_html

    # 1. Resource & inline-only tool metadata contract
    tools = {t.name: t for t in await mcp.list_tools()}
    for tname in ("run_batch_tcl", "run_ooc_synth"):
        meta = tools[tname].meta or {}
        assert meta.get("ui", {}).get("resourceUri") == BUILD_CARD_URI
        assert "com.google.antigravity/ui" not in meta
        assert "goal" in tools[tname].input_schema.get("properties", {})

    resources = {str(r.uri): r for r in await mcp.list_resources()}
    assert BUILD_CARD_URI in resources
    assert resources[BUILD_CARD_URI].mime_type == "text/html;profile=mcp-app"

    card_html = read_build_card_html()
    assert "innerHTML" not in card_html
    assert "style=" not in card_html
    assert "独立控制台" in card_html
    assert "送入 Vitis" in card_html

    # 2. run_batch_tcl(wait=False, goal=...) emits goal, watch_cmd, still_running, console_url
    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )
    fake_job = batch_jobs.BatchJob(
        job_id="20261208_194500_tcl_abc123",
        kind="batch_tcl",
        status="running",
        started_at=time.time(),
        goal="修复 HDMI 时序违例后验证比特流",
        log_path=str(tmp_path / "vivado.log"),
        output_dir=str(tmp_path),
    )

    async def _fake_start(**kwargs):
        assert kwargs.get("goal") == "修复 HDMI 时序违例后验证比特流"
        return fake_job

    monkeypatch.setattr(app_ctx.batch_jobs, "start_batch_tcl", _fake_start)
    ctx = Context(request_context=SimpleNamespace(lifespan_context=app_ctx), mcp_server=mcp)
    try:
        raw = await batch_tools.run_batch_tcl(
            tcl_content="puts ok",
            wait=False,
            goal="修复 HDMI 时序违例后验证比特流",
            ctx=ctx,
        )
        data = json.loads(raw)
        assert data["goal"] == "修复 HDMI 时序违例后验证比特流"
        assert data["still_running"] is True
        assert "watch --job 20261208_194500_tcl_abc123" in data["watch_cmd"]
        assert "?job=20261208_194500_tcl_abc123" in data["console_url"]
        assert "watch_cmd" in data["next_poll_hint"]
    finally:
        await app_ctx.batch_jobs.close()

    # 3. Standalone console HTML carries Vitis handoff & URL job deep-link support
    console_html = (
        Path(__file__).resolve().parents[1] / "src" / "vivado_mcp" / "web" / "console.html"
    ).read_text(encoding="utf-8")
    assert "送入 Vitis" in console_html
    assert "pendingUrlJobId" in console_html

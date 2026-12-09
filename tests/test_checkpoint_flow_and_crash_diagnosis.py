"""非工程检查点流进度解析、旧 .runs 过滤、崩溃根因诊断与微卡片解包回归测试。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path

import pytest

from vivado_mcp.build_eta import parse_runme_step_timings
from vivado_mcp.build_pipeline import compute_build_pipeline, parse_tcl_intent
from vivado_mcp.watch_engine import scan_child_runs_progress


def test_scan_child_runs_progress_ignores_stale_runs_when_min_mtime_set(tmp_path):
    runs_dir = tmp_path / "PRJ_DEMO.runs"
    ooc_dir = runs_dir / "BD_ip_0_synth_1"
    impl_dir = runs_dir / "impl_1"
    ooc_dir.mkdir(parents=True)
    impl_dir.mkdir(parents=True)

    old_ts = time.time() - 3600.0
    for d in (ooc_dir, impl_dir):
        for fn in (".vivado.begin.rst", ".vivado.end.rst", "runme.log"):
            p = d / fn
            p.write_text("done\n", encoding="utf-8")
            os.utime(p, (old_ts, old_ts))

    # Without min_mtime (legacy default), still reports historical runs
    legacy = scan_child_runs_progress([runs_dir])
    assert legacy is not None
    assert "impl_1: done" in legacy[0]

    # With min_mtime = now - 15s (non-project checkpoint job started now), MUST return None!
    fresh = scan_child_runs_progress([runs_dir], min_mtime=time.time() - 15.0)
    assert fresh is None

    # Once impl_1 is actually touched by THIS job, it reports live child progress again
    now_ts = time.time()
    (impl_dir / ".vivado.begin.rst").write_text("begin\n", encoding="utf-8")
    (impl_dir / ".vivado.end.rst").unlink()
    (impl_dir / "runme.log").write_text("Phase 2.4 Update Timing\n", encoding="utf-8")
    os.utime(impl_dir / ".vivado.begin.rst", (now_ts, now_ts))
    os.utime(impl_dir / "runme.log", (now_ts, now_ts))

    live = scan_child_runs_progress([runs_dir], min_mtime=now_ts - 15.0)
    assert live is not None
    assert "impl_1: Phase 2.4 Update Timing" in live[0]


def test_checkpoint_impl_running_and_0xc0000374_crash_diagnosis(tmp_path):
    # Create stale historical project .runs directory (older than job started_at)
    proj_dir = tmp_path / "PRJ_XCZU7EV"
    runs_dir = proj_dir / "PRJ_XCZU7EV.runs"
    for sub in ("synth_1", "impl_1", "BD_ip_0_synth_1"):
        d = runs_dir / sub
        d.mkdir(parents=True)
        old_ts = time.time() - 7200.0
        for fn in (".vivado.begin.rst", ".vivado.end.rst", "runme.log"):
            fp = d / fn
            fp.write_text("old run\n", encoding="utf-8")
            os.utime(fp, (old_ts, old_ts))

    # Non-project checkpoint Tcl script (reproducing Codex 7EV ILA flow)
    job_dir = tmp_path / "job_running"
    job_dir.mkdir()
    tcl_path = job_dir / "batch_run.tcl"
    opt_dcp = (runs_dir / "impl_1" / "XCZU7EV_TOP_opt.dcp").as_posix()
    routed_dcp = (runs_dir / "impl_1" / "XCZU7EV_TOP_routed.dcp").as_posix()
    tcl_path.write_text(
        f"set_param general.maxThreads 8\n"
        f"open_checkpoint {{{opt_dcp}}}\n"
        f"create_debug_core ila_c3d ila\n"
        f"opt_design\n"
        f"read_checkpoint -incremental {{{routed_dcp}}}\n"
        f"place_design\n"
        f"route_design\n"
        f"write_debug_probes -force out.ltx\n"
        f"write_bitstream -force out.bit\n",
        encoding="utf-8",
    )

    intent = parse_tcl_intent(tcl_path)
    assert intent["flow_mode"] == "checkpoint_impl"
    assert intent["planned_stages"] == ["project", "impl", "bitstream"]
    assert "综合" not in intent["target_label"]
    assert "ILA" in intent["target_label"]
    assert intent["script_max_threads"] == 8

    # 1. Running checkpoint job currently in route_design Phase 6.1 with intermediate WNS
    log_path = job_dir / "vivado.log"
    log_path.write_text(
        "# Start of session at: Wed Dec  9 10:37:09 2026\n"
        "Command: open_checkpoint XCZU7EV_TOP_opt.dcp\n"
        "open_checkpoint: Time (s): cpu = 00:02:10 ; elapsed = 00:01:25 . "
        "Memory (MB): peak = 6015.0\n"
        "Command: opt_design\n"
        "opt_design: Time (s): cpu = 00:05:10 ; elapsed = 00:04:22 . "
        "Memory (MB): peak = 8200.5\n"
        "Command: place_design\n"
        "place_design: Time (s): cpu = 00:09:10 ; elapsed = 00:06:18 . "
        "Memory (MB): peak = 10420.0\n"
        "Command: route_design\n"
        "Phase 2.4 Update Timing\n"
        "Time (s): cpu = 00:03:56 ; elapsed = 00:04:16 . Memory (MB): peak = 11207.7 ; gain = 0.0\n"
        "INFO: [Route 35-416] Intermediate Timing Summary | "
        "WNS=-0.189 | TNS=-1.240 | WHS=-0.050 | THS=-12.3|\n"
        "Phase 6.1 Global Iteration 0\n",
        encoding="utf-8",
    )

    parsed = parse_runme_step_timings(log_path)
    assert parsed["flow"] == "impl"
    assert parsed["active_step_id"] == "route_design"
    assert parsed["peak_mem_mb"] == 11207.7
    assert parsed["intermediate_timing"]["wns"] == -0.189
    assert parsed["route_phase_num"] == 6.1

    running_item = {
        "status": "running",
        "kind": "batch_tcl",
        "started_at": time.time() - 600.0,
        "elapsed_sec": 600.0,
        "tcl_path": str(tcl_path),
        "log_path": str(log_path),
        "runs_dir": str(runs_dir),
        "current_phase": "[child] OOC 1/1 · impl_1: done",
        "diagnostics": {"errors": 0, "critical_warnings": 0, "warnings": 0},
    }
    pipe_run = compute_build_pipeline(running_item, source="batch_job")
    assert pipe_run is not None
    assert pipe_run["scope"] == "checkpoint"
    assert pipe_run["active_stage_id"] == "impl"
    assert pipe_run["progress_pct"] is not None and pipe_run["progress_pct"] >= 75
    assert "布局布线" in pipe_run["headline"]
    assert "Phase 6.1 Global Iteration 0" in pipe_run["detail"]
    assert "-0.189" in pipe_run["detail"]
    assert pipe_run["intermediate_timing"]["wns"] == -0.189
    assert pipe_run["peak_mem_mb"] == 11207.7
    assert all(r["name"] != "synth_1" for r in pipe_run["sub_runs"])
    assert pipe_run["sub_runs"][0]["name"] == "checkpoint_impl (非工程流)"
    assert pipe_run["sub_runs"][0]["state"] == "active"

    # 2. Crashed checkpoint job (exit_code = 0xC0000374 in route_design Phase 2.1)
    crash_log = job_dir / "vivado_crash.log"
    crash_log.write_text(
        "# Start of session at: Wed Dec  9 10:15:51 2026\n"
        "Command: opt_design\n"
        "opt_design: Time (s): cpu = 00:05:00 ; elapsed = 00:04:32 . Memory (MB): peak = 8100.0\n"
        "Command: place_design\n"
        "place_design: Time (s): cpu = 00:09:00 ; elapsed = 00:06:32 . "
        "Memory (MB): peak = 10900.0\n"
        "Command: route_design\n"
        "Phase 1 Build RT Design\n"
        "Time (s): cpu = 00:01:24 ; elapsed = 00:00:23 . Memory (MB): peak = 11317.1 ; gain = 0.0\n"
        "Phase 2.1 Fix Topology Constraints\n",
        encoding="utf-8",
    )
    crashed_item = {
        "status": "failed",
        "kind": "batch_tcl",
        "exit_code": 3221226356,
        "started_at": time.time() - 1800.0,
        "finished_at": time.time() - 500.0,
        "elapsed_sec": 1236.5,
        "tcl_path": str(tcl_path),
        "log_path": str(crash_log),
        "runs_dir": str(runs_dir),
        "current_phase": "Phase 2.1 Fix Topology Constraints",
        "diagnostics": {"errors": 0, "critical_warnings": 1, "warnings": 100},
        "forensics": {
            "silent_exit_suspected": True,
            "vivado_init": [
                {"path": "C:/Users/demo/Vivado_init.tcl", "exists": True, "max_threads": "8"}
            ],
            "reason": "命中 Windows 堆/虚拟内存提交上限崩溃 (0xC0000374)",
        },
    }
    pipe_crash = compute_build_pipeline(crashed_item, source="batch_job")
    assert pipe_crash is not None
    assert pipe_crash["active_stage_id"] == "impl"
    assert "0xC0000374" in pipe_crash["headline"]
    assert "route_design" in pipe_crash["headline"]
    prob = pipe_crash["problem"]
    assert prob is not None
    assert prob["stage_id"] == "impl"
    assert prob["exit_code_hex"] == "0xC0000374"
    assert prob["short_tag"] == "崩溃 0xC0000374 · route_design"
    assert prob["failed_subphase"] == "Phase 2.1 Fix Topology Constraints"
    assert prob["peak_mem_mb"] == 11317.1
    assert any("Vivado_init.tcl" in c for c in prob["env_clues"])
    assert any("general.maxThreads 1" in s for s in prob["suggestions"])


def test_vivado_build_card_and_console_bundle_contain_unwrapper_and_causal_ui():
    root = Path(__file__).resolve().parents[1]
    card_html = (root / "src" / "vivado_mcp" / "web" / "build_card.html").read_text(
        encoding="utf-8"
    )
    assert "function unwrapToolPayload(" in card_html
    assert "typeof candidate.result === \"string\"" in card_html
    assert "prog-fill" in card_html
    assert "ensureTickTimer" in card_html

    console_html = (root / "src" / "vivado_mcp" / "web" / "console.html").read_text(
        encoding="utf-8"
    )
    assert "prev-crash-banner" in console_html
    assert "pipe-problem-sugs" in console_html
    assert "实时中间 WNS" in console_html
    assert "pipe-runs-table" in console_html
    assert "live-prog-fill" in console_html
    assert "tabular-nums" in console_html
    assert "nav-wt-tag" in console_html


def test_design_runs_top_to_bottom_order_live_elapsed_and_honest_synth_progress(tmp_path):
    """复现截图问题：Design Runs 按 OOC -> synth_1 -> impl_1 顺序，synth_1 耗时与真实进度对齐。"""
    proj_dir = tmp_path / "PRJ_7EV"
    runs_dir = proj_dir / "PRJ_7EV.runs"
    now_ts = time.time()
    old_ts = now_ts - 3600.0

    # 2 cached OOC IP runs
    for ip_name in ("BD_zynq_ps_0_synth_1", "BD_smartconnect_0_synth_1"):
        d = runs_dir / ip_name
        d.mkdir(parents=True)
        for fn in (".vivado.begin.rst", ".vivado.end.rst", "runme.log"):
            fp = d / fn
            fp.write_text("done\n", encoding="utf-8")
            os.utime(fp, (old_ts, old_ts))

    # Active synth_1: started 381s ago (6m21s), completed RTL Elaborate (24s) & RTL Opt (249s),
    # currently in Start Technology Mapping for 1m48s
    synth_dir = runs_dir / "synth_1"
    synth_dir.mkdir(parents=True)
    begin_f = synth_dir / ".vivado.begin.rst"
    begin_f.write_text("begin\n", encoding="utf-8")
    os.utime(begin_f, (now_ts - 381.0, now_ts - 381.0))
    log_f = synth_dir / "runme.log"
    log_f.write_text(
        "# Start of session at: Wed Dec  9 11:54:00 2026\n"
        "Command: synth_design -top XCZU7EV_TOP\n"
        "Start RTL Elaboration\n"
        "Finished RTL Elaboration : Time (s): cpu = 00:00:24 ; elapsed = 00:00:24 .\n"
        "Start RTL Optimization\n"
        "Finished RTL Optimization : Time (s): cpu = 00:04:10 ; elapsed = 00:04:33 .\n"
        "Start Technology Mapping\n",
        encoding="utf-8",
    )

    tcl_path = tmp_path / "build_all.tcl"
    tcl_path.write_text(
        "open_project PRJ_7EV.xpr\n"
        "launch_runs synth_1 -jobs 4\n"
        "wait_on_run synth_1\n"
        "launch_runs impl_1 -to_step write_bitstream -jobs 4\n"
        "wait_on_run impl_1\n",
        encoding="utf-8",
    )

    item = {
        "status": "running",
        "kind": "batch_tcl",
        "started_at": now_ts - 381.0,
        "elapsed_sec": 381.0,
        "tcl_path": str(tcl_path),
        "runs_dir": str(runs_dir),
        "diagnostics": {"errors": 0, "critical_warnings": 0, "warnings": 0},
    }
    pipe = compute_build_pipeline(item, source="batch_job")
    assert pipe is not None
    assert pipe["active_stage_id"] == "synth"
    # Honest progress for full synth+impl+bit halfway through synth_1 (NOT 58%!)
    assert 10 <= pipe["progress_pct"] <= 34
    # Strict top-to-bottom execution order: IP OOC summary -> synth_1 -> impl_1
    names = [r["name"] for r in pipe["sub_runs"]]
    assert names[0].startswith("IP 预综合 (OOC 2/2)")
    assert names[1] == "synth_1"
    assert names[2] == "impl_1"
    # synth_1 elapsed must reflect live wall-clock (~381s), NOT frozen at 273s!
    synth_row = pipe["sub_runs"][1]
    assert synth_row["elapsed_sec"] is not None and synth_row["elapsed_sec"] >= 375.0
    assert pipe["build_elapsed_sec"] is not None and pipe["build_elapsed_sec"] >= 375.0


def test_watch_cli_progress_bar_format_and_stderr_output(tmp_path, capsys):
    from vivado_mcp.watch_cli import format_terminal_progress_bar, watch_main

    bar_utf = format_terminal_progress_bar(50.0, "布局布线 | 已用 5m00s", encoding="utf-8")
    assert "[Vivado " in bar_utf and "50%" in bar_utf and "█" in bar_utf
    bar_asc = format_terminal_progress_bar(50.0, "route", encoding="cp936")
    assert "#" in bar_asc and "-" in bar_asc and "50%" in bar_asc

    # Running job transitions to completed after 1 tick -> emits stderr bar, pure JSON stdout
    import json
    import threading

    jobs_dir = tmp_path / "wjobs"
    jobs_dir.mkdir()
    log_p = tmp_path / "vivado.log"
    log_p.write_text("Command: opt_design\nPhase 1 Retarget\n", encoding="utf-8")
    meta_p = jobs_dir / "job_bar_1.json"
    meta_p.write_text(
        json.dumps(
            {
                "job_id": "job_bar_1",
                "kind": "batch_tcl",
                "status": "running",
                "started_at": time.time() - 30.0,
                "pid": os.getpid(),
                "log_path": str(log_p),
                "output_dir": str(tmp_path),
            }
        ),
        encoding="utf-8",
    )

    def _finish_soon() -> None:
        time.sleep(0.35)
        meta_p.write_text(
            json.dumps(
                {
                    "job_id": "job_bar_1",
                    "kind": "batch_tcl",
                    "status": "completed",
                    "started_at": time.time() - 31.0,
                    "log_path": str(log_p),
                    "output_dir": str(tmp_path),
                }
            ),
            encoding="utf-8",
        )

    th = threading.Thread(target=_finish_soon, daemon=True)
    th.start()
    capsys.readouterr()
    rc = watch_main(["--job", "job_bar_1", "--poll-seconds", "1"], jobs_dir=jobs_dir)
    th.join(timeout=3.0)
    assert rc == 0
    captured = capsys.readouterr()
    out_obj = json.loads(captured.out.strip())
    assert out_obj["event"] == "completed"
    assert "[Vivado " in captured.err
    assert "100%" in captured.err


def test_impl_substep_elapsed_excludes_synth_live_tail_shrink_and_standalone_reload(tmp_path):
    """回归：impl_1 细步计时剔除 synth_1、live_log_tail 读活跃子日志、
    shrink 保留运行中日志、独立控制台不被外部任务阻塞重载。"""
    from types import SimpleNamespace

    from vivado_mcp.build_eta import BuildHistoryStore, compute_build_eta
    from vivado_mcp.server import compute_worker_busy_state
    from vivado_mcp.tools.console_app_tools import _shrink_payload

    now_ts = time.time()
    job_started = now_ts - 1380.0  # 23m total job elapsed

    proj_dir = tmp_path / "PRJ_7EV"
    runs_dir = proj_dir / "PRJ_7EV.runs"
    synth_dir = runs_dir / "synth_1"
    impl_dir = runs_dir / "impl_1"
    synth_dir.mkdir(parents=True)
    impl_dir.mkdir(parents=True)

    # synth_1 ran from t=0..510s (8m 30s)
    s_begin = synth_dir / ".vivado.begin.rst"
    s_end = synth_dir / ".vivado.end.rst"
    s_log = synth_dir / "runme.log"
    s_begin.write_text("b\n", encoding="utf-8")
    s_end.write_text("e\n", encoding="utf-8")
    s_log.write_text(
        "Command: synth_design -top TOP\n"
        "synth_design: Time (s): cpu = 00:08:00 ; elapsed = 00:08:30 .\n"
        "synth_design completed successfully\n"
        "Exiting Vivado...\n",
        encoding="utf-8",
    )
    os.utime(s_begin, (job_started + 2.0, job_started + 2.0))
    os.utime(s_end, (job_started + 512.0, job_started + 512.0))
    os.utime(s_log, (job_started + 512.0, job_started + 512.0))

    # impl_1 started at t=515s (865s ago); opt_design finished in 301s; now in place_design (~564s)
    i_begin = impl_dir / ".vivado.begin.rst"
    i_log = impl_dir / "runme.log"
    i_begin.write_text("b\n", encoding="utf-8")
    i_log.write_text(
        "# Start of session at: Wed Dec  9 12:00:00 2026\n"
        "Command: init_design\n"
        "init_design: Time (s): cpu = 00:00:05 ; elapsed = 00:00:10 .\n"
        "init_design completed successfully\n"
        "Command: opt_design\n"
        "opt_design: Time (s): cpu = 00:04:00 ; elapsed = 00:04:51 .\n"
        "opt_design completed successfully\n"
        "Command: place_design\n"
        "Phase 2.3 Global Placement Core\n"
        "Phase 2.4 Global Place Phase1\n"
        "INFO: [Place 46-29] placing DSP/BRAM macros\n",
        encoding="utf-8",
    )
    impl_started = now_ts - 865.0
    os.utime(i_begin, (impl_started, impl_started))
    os.utime(i_log, (now_ts - 1.0, now_ts - 1.0))

    parent_log = tmp_path / "vivado.log"
    parent_log.write_text("", encoding="utf-8")  # Quiet parent log while child impl_1 runs

    store = BuildHistoryStore(store_path=tmp_path / "hist.json")
    eta = compute_build_eta(
        status="running",
        kind="batch_tcl",
        runs_dir=runs_dir,
        log_path=parent_log,
        elapsed_sec=1380.0,
        started_at=job_started,
        store=store,
    )
    assert eta is not None
    assert eta["flow"] == "impl"
    # Must use impl_1's own wall clock (~865s), NOT outer batch job's 1380s!
    assert 850.0 <= eta["elapsed_sec"] <= 880.0
    assert isinstance(eta.get("started_at"), float)
    place_step = next(s for s in eta["steps"] if s["id"] == "place_design")
    assert place_step["state"] == "active"
    # place_design elapsed = ~865 - (10 + 291) = ~564s (NOT 1080s = 18m!)
    assert 550.0 <= place_step["elapsed_sec"] <= 580.0
    assert isinstance(place_step.get("started_at"), float)

    pipe = compute_build_pipeline(
        {
            "status": "running",
            "kind": "batch_tcl",
            "started_at": job_started,
            "elapsed_sec": 1380.0,
            "runs_dir": str(runs_dir),
            "log_path": str(parent_log),
            "eta": eta,
            "diagnostics": {"errors": 0, "critical_warnings": 0, "warnings": 0},
        },
        source="batch_job",
    )
    assert pipe is not None
    assert pipe["active_stage_id"] == "impl"
    # Live log tail must pull from active impl_1/runme.log even when parent vivado.log is empty!
    assert pipe["live_log_source"] == "impl_1/runme.log"
    tail_joined = "\n".join(x["text"] for x in pipe["live_log_tail"])
    assert "Phase 2.4 Global Place Phase1" in tail_joined
    assert "placing DSP/BRAM macros" in tail_joined
    # Active sub_run and active substep carry started_at for 1s client ticker
    impl_row = next(r for r in pipe["sub_runs"] if r["name"] == "impl_1")
    assert impl_row["state"] == "active"
    assert isinstance(impl_row.get("started_at"), float)
    act_sub = next(s for s in pipe["active_substeps"] if s["id"] == "place_design")
    assert isinstance(act_sub.get("started_at"), float)

    # _shrink_payload Tier 2 must preserve running job's log_tail while trimming finished jobs
    big_lines = [{"line": i, "text": "x" * 200} for i in range(1, 50)]
    payload = {
        "batch_jobs": [
            {
                "job_id": "done_1",
                "status": "completed",
                "log_tail": list(big_lines),
                "phases": [{"line": i, "text": "p" * 80} for i in range(30)],
            },
            {
                "job_id": "run_1",
                "status": "running",
                "log_tail": [{"line": i, "text": f"live line {i}"} for i in range(1, 10)],
                "phases": [{"line": 1, "text": "Phase 2.4"}],
            },
        ],
        "inspected_targets": [],
        "remote_runs": [],
    }
    shrunk = _shrink_payload(payload, limit_bytes=4096)
    by_id = {j["job_id"]: j for j in shrunk["batch_jobs"]}
    assert by_id["done_1"]["log_tail"] == []
    assert len(by_id["run_1"]["log_tail"]) == 6
    assert by_id["run_1"]["log_tail"][-1]["text"] == "live line 9"

    # Standalone console must NOT mark itself busy for a running job owned by another PID
    fake_ctx = SimpleNamespace(
        session_manager=SimpleNamespace(_sessions={}),
        batch_jobs=SimpleNamespace(
            _jobs={
                "ext_job": SimpleNamespace(
                    job_id="ext_job", status="running", owner_pid=os.getpid() + 99999
                )
            },
            _processes={},
        ),
        debug_services=SimpleNamespace(_services={}),
        run_monitors=SimpleNamespace(_monitors={}),
    )
    busy, reason = compute_worker_busy_state(fake_ctx)
    assert busy is False and reason == ""

    # Built console.html carries 1s live timer infrastructure and fixes buildNavCards typo
    root = Path(__file__).resolve().parents[1]
    console_html = (root / "src" / "vivado_mcp" / "web" / "console.html").read_text(
        encoding="utf-8"
    )
    main_mjs = (root / "ui" / "console" / "main.mjs").read_text(encoding="utf-8")
    assert "tickLiveTimers" in main_mjs
    assert "buildNavCards" not in main_mjs
    assert "data-live-since" in console_html
    assert "live-tail-head" in console_html
    assert "live-timer" in console_html
    assert "buildNavCards" not in console_html


def test_standalone_console_ignores_inherited_loaded_fp_and_exposes_html_fp(monkeypatch):
    """回归：独立控制台不继承旧 OTTER_MCP_LOADED_FP，且暴露 html_fp 支持自动热刷新。"""
    from vivado_mcp.console_http import clear_inherited_proxy_env
    from vivado_mcp.mcp_proxy import ENV_LOADED_FP, ENV_PROXY_PID, get_backend_reload_status
    from vivado_mcp.tools.console_app_tools import _console_html_fingerprint

    # 1. Poisoned inherited OTTER_MCP_LOADED_FP without proxy PID -> MUST NOT report code_stale!
    monkeypatch.delenv(ENV_PROXY_PID, raising=False)
    monkeypatch.setenv(ENV_LOADED_FP, "1:1")
    st = get_backend_reload_status(busy=False)
    assert st["proxy_managed"] is False
    assert st["code_stale"] is False

    # 2. clear_inherited_proxy_env strips all proxy IPC / fingerprint keys
    env = {
        "OTTER_MCP_PROXY_PID": "1234",
        "OTTER_MCP_LOADED_FP": "1:1",
        "OTTER_MCP_WATCH_ROOT": "/old",
        "OTTER_MCP_WORKER_GEN": "3",
        "KEEP_ME": "yes",
    }
    clear_inherited_proxy_env(env)
    assert "OTTER_MCP_LOADED_FP" not in env
    assert "OTTER_MCP_WATCH_ROOT" not in env
    assert "OTTER_MCP_WORKER_GEN" not in env
    assert "OTTER_MCP_PROXY_PID" not in env
    assert env["KEEP_ME"] == "yes"

    # 3. html_fp non-empty & auto-update UI hooks present
    hfp = _console_html_fingerprint()
    assert ":" in hfp
    root = Path(__file__).resolve().parents[1]
    console_html = (root / "src" / "vivado_mcp" / "web" / "console.html").read_text(
        encoding="utf-8"
    )
    assert "待空闲自动更新" in console_html
    assert "html_fp" in console_html


def test_build_total_duration_wall_clock_breakdown_and_orphan_mtime(tmp_path):
    from vivado_mcp.batch_jobs import BatchJob, BatchJobRegistry
    from vivado_mcp.build_pipeline import compute_build_pipeline

    runs = tmp_path / "PRJ_DEMO.runs"
    sdir = runs / "synth_1"
    idir = runs / "impl_1"
    sdir.mkdir(parents=True)
    idir.mkdir(parents=True)

    now = time.time()
    t0 = now - 3600.0  # started 1h ago

    # synth_1 real wall-clock 700s (11m40s), core synth_design 640s
    (sdir / ".vivado.begin.rst").write_text("", encoding="utf-8")
    (sdir / ".vivado.end.rst").write_text("", encoding="utf-8")
    (sdir / "runme.log").write_text(
        "synth_design: Time (s): cpu = 00:09:30 ; elapsed = 00:10:40 .\n"
        "synth_design completed successfully\n",
        encoding="utf-8",
    )
    os.utime(sdir / ".vivado.begin.rst", (t0 + 60, t0 + 60))
    os.utime(sdir / ".vivado.end.rst", (t0 + 760, t0 + 760))
    os.utime(sdir / "runme.log", (t0 + 760, t0 + 760))

    # impl_1 real wall-clock 2460s (41m), core steps sum 2100s (35m)
    (idir / ".vivado.begin.rst").write_text("", encoding="utf-8")
    (idir / ".vivado.end.rst").write_text("", encoding="utf-8")
    (idir / "runme.log").write_text(
        "Command: opt_design\nopt_design: Time (s): cpu = 00:05:00 ; elapsed = 00:05:00 .\n"
        "Command: place_design\nplace_design: Time (s): cpu = 00:15:00 ; elapsed = 00:15:00 .\n"
        "Command: route_design\nroute_design: Time (s): cpu = 00:15:00 ; elapsed = 00:15:00 .\n"
        "route_design completed successfully\n",
        encoding="utf-8",
    )
    os.utime(idir / ".vivado.begin.rst", (t0 + 770, t0 + 770))
    os.utime(idir / ".vivado.end.rst", (t0 + 3230, t0 + 3230))
    os.utime(idir / "runme.log", (t0 + 3230, t0 + 3230))

    # Completed batch job total wall-clock = 3360s (56m), including 200s BD/XSA overhead
    job_item = {
        "job_id": "20261209_demo",
        "kind": "batch_tcl",
        "status": "completed",
        "started_at": t0,
        "finished_at": t0 + 3360.0,
        "elapsed_sec": 3360.0,
        "runs_dir": str(runs),
    }
    pipe = compute_build_pipeline(job_item, source="batch_job")
    assert pipe is not None
    assert pipe["build_elapsed_sec"] == 3360.0
    bd = pipe["duration_breakdown"]
    assert bd["timing_source"] == "wall_clock"
    assert bd["synth_sec"] == 700.0
    assert bd["impl_sec"] == 2460.0
    assert bd["other_sec"] == 200.0

    # Offline inspected dir sums true run wall-clocks (700 + 2460 = 3160s), NOT shrunk 2740s
    insp_pipe = compute_build_pipeline(
        {"runs_dir": str(runs), "status": "completed"}, source="inspected"
    )
    assert insp_pipe is not None
    assert insp_pipe["build_elapsed_sec"] == 3160.0
    assert insp_pipe["duration_breakdown"]["timing_source"] == "runs_sum"

    # Orphaned job uses log mtime (~45s after start), NOT restart time hours later!
    orphan_log = tmp_path / "orphan.log"
    orphan_log.write_text("Command: synth_design\n", encoding="utf-8")
    os.utime(orphan_log, (t0 + 45.0, t0 + 45.0))
    reg = BatchJobRegistry(jobs_dir=tmp_path / "jobs")
    orphan_job = BatchJob(
        job_id="orphan_1",
        kind="batch_tcl",
        status="running",
        started_at=t0,
        log_path=str(orphan_log),
    )
    reg._mark_orphaned_job(orphan_job)
    assert orphan_job.status == "failed"
    assert 44.0 <= orphan_job.elapsed_sec <= 46.0


@pytest.mark.asyncio
async def test_batch_spawn_uses_file_backed_stdio_not_pipe(tmp_path, monkeypatch):
    """Prevent Windows 4-8 KB pipe buffer deadlocks (65335855 postmortem)."""
    import io

    from vivado_mcp.batch_jobs import BatchJobRegistry

    tcl = tmp_path / "demo.tcl"
    tcl.write_text('puts "ok"\n', encoding="utf-8")
    jobs_dir = tmp_path / "jobs"
    reg = BatchJobRegistry(jobs_dir=jobs_dir)

    seen_kwargs: dict[str, object] = {}

    class _DoneProc:
        pid = os.getpid()
        stdout = None
        stderr = None

        async def wait(self):
            return 1

    async def _fake_exec(*cmd, **kwargs):
        seen_kwargs.update(kwargs)
        # Write directly to the passed file handle to prove Vivado writes to disk, not PIPE
        out_f = kwargs.get("stdout")
        err_f = kwargs.get("stderr")
        if hasattr(out_f, "write"):
            out_f.write(b"INFO: [IP_Flow 19-6926] IPCACHE line\n")
            out_f.flush()
        if hasattr(err_f, "write"):
            err_f.write(b"ERROR: synthetic stderr failure\n")
            err_f.flush()
        return _DoneProc()

    monkeypatch.setattr("vivado_mcp.batch_jobs.find_vivado", lambda _p=None: "vivado.bat")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    job = await reg.start_batch_tcl(tcl_file=str(tcl), cwd=str(tmp_path))
    await reg._tasks[job.job_id]

    assert isinstance(seen_kwargs.get("stdout"), io.BufferedWriter)
    assert isinstance(seen_kwargs.get("stderr"), io.BufferedWriter)
    assert seen_kwargs.get("stdin") == subprocess.DEVNULL
    snap = reg.get_job(job.job_id)
    assert snap is not None and snap.status == "failed"
    assert any("synthetic stderr failure" in ln["text"] for ln in snap.log_tail)


def test_dead_vivado_pid_evicts_lock_even_when_owner_pid_alive(tmp_path, monkeypatch):
    """A dead Vivado PID must NOT hold a project lock alive via a long-lived MCP owner_pid."""
    from vivado_mcp import batch_jobs, concurrency

    cur_pid = os.getpid()
    dead_vivado_pid = 987654
    monkeypatch.setattr(concurrency, "is_pid_alive", lambda pid: pid == cur_pid)
    monkeypatch.setattr(batch_jobs, "is_pid_alive", lambda pid: pid == cur_pid)

    proj = tmp_path / "PRJ_K7"
    proj.mkdir()
    jobs_dir = tmp_path / "jobs"

    # Write a lock whose owner_pid is ALIVE (MCP server) but whose Vivado pid is DEAD
    ok, _ = concurrency.try_acquire_project_lock(
        proj,
        job_id="dead_job_1",
        client="Antigravity",
        pid=dead_vivado_pid,
        owner_pid=cur_pid,
        jobs_dir=jobs_dir,
    )
    assert ok is True
    assert concurrency.list_active_project_locks(jobs_dir) == []

    # Next acquire must immediately evict the stale lock without conflict_same_project!
    ok2, holder = concurrency.try_acquire_project_lock(
        proj,
        job_id="fresh_job_2",
        client="Antigravity",
        pid=cur_pid,
        owner_pid=cur_pid,
        jobs_dir=jobs_dir,
    )
    assert ok2 is True and holder is not None and holder["job_id"] == "fresh_job_2"

    # collect_active_vivado_builds & BatchJobRegistry._is_remote_job_alive also treat it as dead
    active = concurrency.collect_active_vivado_builds(
        batch_jobs=[
            {
                "job_id": "dead_job_1",
                "status": "running",
                "pid": dead_vivado_pid,
                "owner_pid": cur_pid,
                "project": "PRJ_K7",
            }
        ],
        jobs_dir=jobs_dir,
    )
    assert not any(a.get("job_id") == "dead_job_1" for a in active)

    reg = batch_jobs.BatchJobRegistry(jobs_dir=jobs_dir)
    dead_job = batch_jobs.BatchJob(
        job_id="dead_job_1",
        kind="batch_tcl",
        status="running",
        started_at=time.time() - 60.0,
        pid=dead_vivado_pid,
        owner_pid=cur_pid,
    )
    assert reg._is_remote_job_alive(dead_job) is False


def test_post_run_progress_never_drops_to_15_and_large_watch_timeout_scales(tmp_path):
    from vivado_mcp.build_pipeline import compute_build_pipeline
    from vivado_mcp.watch_engine import _DEFAULT_CLI_MAX_TIMEOUT, estimate_watch_profile

    runs = tmp_path / "PRJ_K7.runs"
    sdir = runs / "synth_1"
    idir = runs / "impl_1"
    sdir.mkdir(parents=True)
    idir.mkdir(parents=True)
    now = time.time()
    t0 = now - 1800.0

    # synth_1 done, impl_1 done, parent batch job still running post-route report/XSA Tcl
    for d in (sdir, idir):
        (d / ".vivado.begin.rst").write_text("", encoding="utf-8")
        (d / ".vivado.end.rst").write_text("", encoding="utf-8")
        os.utime(d / ".vivado.begin.rst", (t0 + 10, t0 + 10))
        os.utime(d / ".vivado.end.rst", (now - 10, now - 10))
    (sdir / "runme.log").write_text("synth_design completed successfully\n", encoding="utf-8")
    (idir / "runme.log").write_text("route_design completed successfully\n", encoding="utf-8")

    pipe = compute_build_pipeline(
        {
            "job_id": "post_impl_running",
            "kind": "batch_tcl",
            "status": "running",
            "started_at": t0,
            "elapsed_sec": 1800.0,
            "runs_dir": str(runs),
        },
        source="batch_job",
    )
    assert pipe is not None
    assert pipe["progress_pct"] >= 95
    assert "收尾" in pipe["headline"]

    # Large historical build (>12m) expands watch auto timeout above 1800s up to 5400s
    assert _DEFAULT_CLI_MAX_TIMEOUT >= 7200
    (idir / "runme.log").write_text(
        "opt_design: Time (s): cpu = 00:05:00 ; elapsed = 00:05:00 .\n"
        "place_design: Time (s): cpu = 00:15:00 ; elapsed = 00:15:00 .\n"
        "route_design: Time (s): cpu = 00:25:00 ; elapsed = 00:25:00 .\n",
        encoding="utf-8",
    )
    prof = estimate_watch_profile(run_dir=idir, run_name="impl_1")
    assert prof.timeout_seconds == 5400


def test_run_batch_cli_detach_and_cooperative_wait(tmp_path, monkeypatch, capsys):
    import json

    from vivado_mcp.run_batch_cli import run_batch_main

    tcl = tmp_path / "build.tcl"
    tcl.write_text('puts "hello"\n', encoding="utf-8")
    jobs_dir = tmp_path / "jobs"

    class _QuickProc:
        pid = os.getpid()
        stdout = None
        stderr = None

        async def wait(self):
            await asyncio.sleep(0.05)
            return 0

    async def _fake_exec(*cmd, **kwargs):
        # Touch vivado.log so watch sees clean completion
        if "-log" in cmd:
            log_p = Path(cmd[cmd.index("-log") + 1])
            log_p.parent.mkdir(parents=True, exist_ok=True)
            log_p.write_text("INFO: [Common 17-206] Exiting Vivado\n", encoding="utf-8")
        return _QuickProc()

    monkeypatch.setattr("vivado_mcp.batch_jobs.find_vivado", lambda _p=None: "vivado.bat")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    # 1. --detach returns immediately with job_id & watch_cmd JSON
    rc_det = run_batch_main(
        ["--tcl", str(tcl), "--detach", "--goal", "detach test"],
        jobs_dir=jobs_dir,
    )
    assert rc_det == 0
    det_out = json.loads(capsys.readouterr().out.strip())
    assert det_out["job_id"] and "vivado_mcp watch --job" in det_out["watch_cmd"]

    # 2. Cooperative wait mode runs watch on the same event loop & returns exit 0 JSON
    rc_wait = run_batch_main(
        ["--tcl", str(tcl), "--poll-seconds", "1", "--quiet"],
        jobs_dir=jobs_dir,
    )
    assert rc_wait == 0
    wait_out = json.loads(capsys.readouterr().out.strip())
    assert wait_out["event"] == "completed" and wait_out["exit_code"] == 0

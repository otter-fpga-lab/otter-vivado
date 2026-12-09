"""非工程检查点流进度解析、旧 .runs 过滤、崩溃根因诊断与微卡片解包回归测试。"""

from __future__ import annotations

import os
import time
from pathlib import Path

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

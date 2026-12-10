"""VIV-1/2/4/6: watch 历史匹配、自动续挂、早错截断、xpr_build 流程与 CLI 别名（全模拟）。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.test_watch_engine import _FakeClock, _write_xpr
from vivado_mcp.concurrency import classify_tcl_flow
from vivado_mcp.run_batch_cli import run_batch_main
from vivado_mcp.watch_cli import _WatchArgumentParser, add_watch_arguments
from vivado_mcp.watch_engine import (
    WatchProfile,
    WatchResult,
    _find_prev_job_elapsed,
    estimate_watch_profile,
    watch_target_async,
)
from vivado_mcp.xpr_build_flow import build_xpr_build_tcl


def _job(jobs_dir: Path, jid: str, **fields) -> None:
    data = {"job_id": jid, "kind": "batch_tcl", "status": "completed", **fields}
    (jobs_dir / f"{jid}.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    ("tcl", "flow"),
    [
        ("open_project a.xpr\nreset_run synth_1\nlaunch_runs impl_1 -to_step write_bitstream",
         "full"),
        ("open_project a.xpr\nreset_run impl_1\nlaunch_runs impl_1 \\\n  -jobs 8", "impl"),
        ("open_project a.xpr\nlaunch_runs synth_1\nwait_on_run synth_1", "synth"),
        ("read_verilog x.v\nsynth_design -rtl -top t", "elab"),
        ("synth_design -top t -mode out_of_context", "ooc"),
        ("# launch_runs impl_1\nputs hi", "other"),
    ],
)
def test_classify_tcl_flow(tcl, flow):
    assert classify_tcl_flow(tcl) == flow


def test_prev_job_matches_same_xpr_and_flow_only(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    a = tmp_path / "wt_a" / "PRJ.xpr"
    b = tmp_path / "wt_b" / "PRJ.xpr"
    # 同名工程不同 worktree 与同 xpr 的短 elaboration 作业都不能被采信
    _job(jobs, "j1", project="PRJ", top="TOP", xpr_path=str(b), flow="full", elapsed_sec=100.0)
    _job(jobs, "j2", project="PRJ", top="TOP", xpr_path=str(a), flow="elab", elapsed_sec=300.0)
    assert _find_prev_job_elapsed(jobs, top="TOP", project="PRJ", xpr=str(a), flow="full") is None
    _job(jobs, "j3", project="PRJ", top="TOP", xpr_path=str(a), flow="full", elapsed_sec=2700.0)
    assert _find_prev_job_elapsed(jobs, top="TOP", xpr=str(a), flow="full") == 2700.0
    # 无 xpr 的工程作业：空/同 top 都不匹配；只有 OOC 允许按 top
    assert _find_prev_job_elapsed(jobs, top="TOP", project="PRJ") is None
    assert _find_prev_job_elapsed(jobs, top="", project="") is None


def test_job_profile_derives_xpr_from_tcl_for_legacy_records(tmp_path):
    proj = tmp_path / "prj"
    proj.mkdir()
    xpr = _write_xpr(proj / "PRJ.xpr", part="xczu7ev-ffvc1156-2-i", top="TOP")
    full_tcl = tmp_path / "full.tcl"
    full_tcl.write_text(
        f"open_project {{{xpr.as_posix()}}}\nreset_run synth_1\nlaunch_runs impl_1\n",
        encoding="utf-8",
    )
    elab_tcl = tmp_path / "elab.tcl"
    elab_tcl.write_text(f"open_project {{{xpr.as_posix()}}}\nsynth_design -rtl\n", encoding="utf-8")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    _job(jobs, "old_full", tcl_path=str(full_tcl), project="PRJ", elapsed_sec=2722.0)
    _job(jobs, "old_elab", tcl_path=str(elab_tcl), project="PRJ", elapsed_sec=300.0)
    cur = {"job_id": "cur", "kind": "batch_tcl", "status": "running", "top": "", "part": "",
           "project": "PRJ", "tcl_path": str(full_tcl), "output_dir": str(tmp_path / "out")}
    prof = estimate_watch_profile(job=cur, jobs_dir=jobs)
    assert prof.tier == "large"
    assert prof.prev_elapsed_sec == 2722.0
    assert prof.timeout_seconds == 5400
    assert "flow=full" in prof.basis


def test_early_error_keeps_400_chars_and_shortens_paths():
    long_path = "E:/Huatai/23_KY/04_Project/PRJ/PRJ.srcs/sources_1/bd/BD/ip/BD_zynq_0/BD_zynq_0.xci"
    line = f"ERROR: [Vivado 12-3563] The Nested sub-design '{long_path}' is stale " + "x" * 120
    res = WatchResult(
        event="early_error", exit_code=2, target="j", run_name="impl_1", until="complete",
        elapsed_sec=1.0, error_lines=[line],
    )
    err = res.to_compact_dict()["errors"][0]
    assert ".../ip/BD_zynq_0/BD_zynq_0.xci" in err
    assert "E:/Huatai" not in err
    assert "is stale" in err and len(err) <= 400


async def test_auto_timeout_rearms_while_healthy_until_hard_cap(tmp_path):
    rdir = tmp_path / "to.runs" / "impl_1"
    rdir.mkdir(parents=True)
    (rdir / ".vivado.begin.rst").write_text('<Process Pid="7777"/>', encoding="utf-8")
    log_f = rdir / "runme.log"
    log_f.write_text("Phase 1 Starting\n", encoding="utf-8")
    clock = _FakeClock(0.0)
    grow = {"on": True}

    async def tick(_sec):
        if grow["on"]:
            log_f.write_text(log_f.read_text(encoding="utf-8") + "Phase 2 Routing\n",
                             encoding="utf-8")
        clock.advance(10.0)

    mem_ok = {"ram_total_gb": 64.0, "ram_pct": 50.0, "ram_avail_gb": 30.0}
    prof = WatchProfile("medium", 300, 30, "test")
    msgs: list[str] = []
    with (
        patch("vivado_mcp.watch_engine.is_pid_alive", return_value=True),
        patch("vivado_mcp.watch_engine.get_host_memory", return_value=mem_ok),
        patch("vivado_mcp.watch_engine.time.monotonic", clock),
        patch("vivado_mcp.watch_engine.asyncio.sleep", side_effect=tick),
        patch("vivado_mcp.watch_engine.estimate_watch_profile", return_value=prof),
    ):
        res = await watch_target_async(
            run_dir=rdir, stall_seconds=0, timeout_seconds="auto", poll_seconds=5,
            max_timeout_seconds=100, on_progress=lambda _p, m: msgs.append(m),
        )
        assert res.event == "timeout" and res.exit_code == 4
        assert res.elapsed_sec >= 100.0
        assert "硬上限" in res.hint
        assert any("自动续挂" in m for m in msgs)

        grow["on"] = False
        clock.now = 0.0
        res_idle = await watch_target_async(
            run_dir=rdir, stall_seconds=0, timeout_seconds="auto", poll_seconds=5,
            max_timeout_seconds=100,
        )
        assert res_idle.event == "timeout" and res_idle.elapsed_sec < 60.0
        assert "无日志" in res_idle.hint


def test_xpr_build_tcl_variants(tmp_path):
    xpr = tmp_path / "PRJ.xpr"
    xpr.write_text("<Project/>", encoding="utf-8")
    auto = build_xpr_build_tcl(xpr)
    assert "NEEDS_REFRESH $S" in auto and "reset_run synth_1" in auto
    assert "launch_runs impl_1 -to_step write_bitstream" in auto
    assert "INCREMENTAL_CHECKPOINT" in auto
    assert classify_tcl_flow(auto) == "full"
    impl = build_xpr_build_tcl(xpr, start="impl", export_xsa=True, jobs=4)
    assert "reset_run synth_1" not in impl and "set_property NEEDS_REFRESH false $S" in impl
    assert "write_hw_platform -fixed -include_bit -force" in impl and "-jobs 4" in impl
    assert classify_tcl_flow(impl) == "impl"
    synth_only = build_xpr_build_tcl(xpr, start="synth", to_step="synth")
    assert "launch_runs impl_1" not in synth_only
    with pytest.raises(ValueError):
        build_xpr_build_tcl(xpr, start="medium")
    with pytest.raises(FileNotFoundError):
        build_xpr_build_tcl(tmp_path / "missing.xpr")


def test_run_batch_print_tcl_and_arg_checks(tmp_path, capsys):
    xpr = tmp_path / "PRJ.xpr"
    xpr.write_text("<Project/>", encoding="utf-8")
    rc = run_batch_main(["--flow", "xpr_build", "--xpr", str(xpr), "--from", "impl", "--print-tcl"])
    assert rc == 0
    assert "launch_runs impl_1" in capsys.readouterr().out
    assert run_batch_main(["--flow", "xpr_build"]) == 1
    assert run_batch_main(["--xpr", str(xpr)]) == 1


def test_watch_cli_flag_aliases():
    parser = add_watch_arguments(_WatchArgumentParser(prog="t"))
    ns = parser.parse_args(["--job-id", "j1", "--timeout-seconds", "600", "--stall", "0"])
    assert (ns.job, ns.timeout, ns.stall_seconds) == ("j1", "600", "0")


async def test_mcp_run_batch_tcl_xpr_build_validation(tmp_path):
    from vivado_mcp.tools.batch_tools import run_batch_tcl

    out = await run_batch_tcl(xpr_build={"from": "impl"})
    assert "需要 xpr" in out
    out2 = await run_batch_tcl(tcl_content="puts 1", xpr_build={"xpr": str(tmp_path / "a.xpr")})
    assert "tcl_file/tcl_content" in out2

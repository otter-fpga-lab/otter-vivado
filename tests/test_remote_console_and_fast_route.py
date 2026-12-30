"""远程 Linux 控制台/MCP 接入 + Windows xpr_build 增量快照与 0xC0000374 单步回退测试。"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from vivado_mcp import remote_bridge as rb
from vivado_mcp.batch_jobs import BatchJobRegistry
from vivado_mcp.console_http import _validate_action_payload
from vivado_mcp.remote_build import core as rcore
from vivado_mcp.run_batch_cli import run_batch_main
from vivado_mcp.server import AppContext
from vivado_mcp.tools.batch_tools import remote_build as mcp_remote_build
from vivado_mcp.tools.batch_tools import run_batch_tcl
from vivado_mcp.tools.console_app_tools import collect_console_state, execute_console_action
from vivado_mcp.vivado.session_manager import SessionManager
from vivado_mcp.xpr_build_flow import (
    build_fast_bit_first_resume_tcl,
    build_xpr_build_tcl,
    find_project_routed_dcp,
)


def _write_minimal_xpr(root: Path, *, missing_src: bool = False) -> Path:
    proj = root / "PRJ_DEMO"
    srcs = proj / "PRJ_DEMO.srcs" / "sources_1" / "new"
    srcs.mkdir(parents=True)
    if not missing_src:
        (srcs / "top.v").write_text(
            "module top(input a, output b); assign b = a; endmodule\n",
            encoding="utf-8",
        )
    xpr = proj / "PRJ_DEMO.xpr"
    xpr.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Project Version="7" Minor="70" Path="x">\n'
        '  <Configuration><Option Name="Part" Val="xczu7ev-ffvc1156-2-i"/></Configuration>\n'
        '  <FileSets Version="1" Minor="32">\n'
        '    <FileSet Name="sources_1" Type="DesignSrcs" RelSrcDir="$PSRCDIR/sources_1">\n'
        '      <File Path="$PSRCDIR/sources_1/new/top.v"/>\n'
        '      <Config><Option Name="TopModule" Val="top"/></Config>\n'
        '    </FileSet>\n'
        '    <FileSet Name="constrs_1" Type="Constrs" RelSrcDir="$PSRCDIR/constrs_1"/>\n'
        '  </FileSets>\n'
        '  <Runs Version="1" Minor="22">\n'
        '    <Run Id="synth_1" Type="Ft3:Synth" SrcSet="sources_1" State="current"/>\n'
        '    <Run Id="impl_1" Type="Ft2:EntireDesign" SynthRun="synth_1" State="current"/>\n'
        '  </Runs>\n'
        '</Project>\n',
        encoding="utf-8",
    )
    return xpr


def _write_remote_config(path: Path, *, shared_win: Path | None = None) -> Path:
    host_cfg: dict = {
        "ssh_alias": "linux-7950x",
        "scheduler": "nohup",
        "work_root": "/srv/vivado-builds",
        "max_jobs": 4,
        "max_parallel_builds": 1,
        "warn_free_gib": 30,
        "min_free_gib": 10,
        "tools": {"vivado": {"2024.2": "/opt/amd/Vivado/2024.2"}, "petalinux": {}},
    }
    if shared_win is not None:
        host_cfg["shared"] = {
            "windows_root": "\\\\linux-7950x\\share",
            "linux_root": "/srv/vivado-share",
        }
    path.write_text(
        json.dumps({"schema_version": 1, "hosts": {"linux7950x": host_cfg}}, indent=2),
        encoding="utf-8",
    )
    return path


# ---- Block 2: xpr_build incremental & route_mode tests ----


def test_xpr_build_incremental_auto_off_and_explicit(tmp_path):
    xpr = _write_minimal_xpr(tmp_path)
    cache_dir = tmp_path / "incr_cache"

    auto_tcl = build_xpr_build_tcl(xpr, incremental="auto", incr_cache_dir=cache_dir)
    assert "otter_ref_dcp" in auto_tcl
    assert "file copy -force $otter_prev_routed $otter_ref_dcp" in auto_tcl
    assert "incremental_ref_updated=" in auto_tcl
    assert "set_property INCREMENTAL_CHECKPOINT $otter_orig_incr $I" in auto_tcl
    # 缓存目录在工程外部
    assert str(xpr.parent).replace("\\", "/") not in str(cache_dir).replace("\\", "/")

    off_tcl = build_xpr_build_tcl(xpr, incremental="off", incr_cache_dir=cache_dir)
    assert 'incremental=off' in off_tcl
    assert 'set_property INCREMENTAL_CHECKPOINT "" $I' in off_tcl

    ref_dcp = tmp_path / "good_routed.dcp"
    ref_dcp.write_text("dummy", encoding="utf-8")
    exp_tcl = build_xpr_build_tcl(xpr, incremental=str(ref_dcp), incr_cache_dir=cache_dir)
    assert "incremental=explicit" in exp_tcl
    assert ref_dcp.as_posix() in exp_tcl

    with pytest.raises(FileNotFoundError):
        build_xpr_build_tcl(xpr, incremental=str(tmp_path / "no_such.dcp"))


def test_xpr_build_route_mode_fast_fallback_and_bit_first(tmp_path):
    xpr = _write_minimal_xpr(tmp_path)
    cache_dir = tmp_path / "cache" / "incr_refs"

    fb_tcl = build_xpr_build_tcl(
        xpr,
        start="impl",
        route_mode="fast_fallback",
        route_threads=4,
        incr_cache_dir=cache_dir,
    )
    assert "route_mode=fast_fallback threads=4" in fb_tcl
    assert "otter_is_route_crash" in fb_tcl
    assert "reset_run -prev_step impl_1" in fb_tcl
    assert "set_property STEPS.ROUTE_DESIGN.TCL.PRE $otter_orig_route_pre $I" in fb_tcl
    assert "reset_run synth_1" not in fb_tcl
    # 生成的临时钩子脚本内容正确
    hooks_dir = cache_dir.parent / "flow_hooks"
    fast_hook = (hooks_dir / "otter_fast_route_pre_4t.tcl").read_text(encoding="utf-8")
    safe_hook = (hooks_dir / "otter_safe_route_pre_1t.tcl").read_text(encoding="utf-8")
    assert "set_param general.maxThreads 4" in fast_hook
    assert "set_param general.maxThreads 1" in safe_hook

    bf_tcl = build_xpr_build_tcl(
        xpr,
        start="impl",
        route_mode="fast_bit_first",
        route_threads=4,
        export_xsa=True,
        incr_cache_dir=cache_dir,
    )
    assert "route_mode=fast_bit_first threads=4" in bf_tcl
    assert "STEPS.PHYS_OPT_DESIGN.IS_ENABLED" in bf_tcl
    assert bf_tcl.index("write_bitstream -force") < bf_tcl.index("write_checkpoint -force")
    assert "OTTER_FLOW: bit_ready=1 (pre-dcp)" in bf_tcl

    resume_tcl = build_fast_bit_first_resume_tcl(xpr, export_xsa=True)
    assert "set_param general.maxThreads 1" in resume_tcl
    assert "open_checkpoint $resume_dcp" in resume_tcl
    assert "write_bitstream -force" in resume_tcl

    with pytest.raises(ValueError, match="route_mode"):
        build_xpr_build_tcl(xpr, route_mode="bogus")


def test_find_project_routed_dcp_prefers_postroute_physopt(tmp_path):
    xpr = _write_minimal_xpr(tmp_path)
    impl_dir = xpr.parent / "PRJ_DEMO.runs" / "impl_1"
    impl_dir.mkdir(parents=True)
    routed = impl_dir / "top_routed.dcp"
    routed.write_text("r", encoding="utf-8")
    assert find_project_routed_dcp(xpr) == routed
    post = impl_dir / "top_postroute_physopt.dcp"
    post.write_text("p", encoding="utf-8")
    assert find_project_routed_dcp(xpr) == post


class _FakeProc:
    def __init__(self, rc: int, pid: int, on_wait=None):
        self.returncode = rc
        self.pid = pid
        self.stdout = None
        self.stderr = None
        self._on_wait = on_wait

    async def wait(self) -> int:
        if self._on_wait:
            self._on_wait()
        return self.returncode


@pytest.mark.asyncio
async def test_batch_job_auto_retries_on_0xC0000374_heap_crash(tmp_path):
    reg = BatchJobRegistry(jobs_dir=tmp_path / "jobs")
    spawned: list[list[str]] = []
    rcs = [3221226356, 0]

    async def fake_spawn(cmd, cwd, env, stdout_path=None, stderr_path=None):
        spawned.append(list(cmd))
        idx = len(spawned) - 1
        return _FakeProc(rcs[idx], 40000 + idx)

    viv_bin = "C:/Xilinx/Vivado/2024.2/bin/vivado.bat"
    with (
        patch.object(reg, "_spawn_process", side_effect=fake_spawn),
        patch("vivado_mcp.batch_jobs.find_vivado", return_value=viv_bin),
        patch("vivado_mcp.batch_jobs.get_vivado_version", return_value="2024.2"),
    ):
        job = await reg.start_batch_tcl(
            tcl_content="puts hi\n",
            heap_crash_retry_tcl="set_param general.maxThreads 1\nputs resumed\n",
            goal="test fallback",
        )
        finished, timed_out = await reg.wait_job(job.job_id, timeout_seconds=10)
    assert not timed_out
    assert finished.status == "completed"
    assert len(spawned) == 2
    assert any("heap_fallback_resume.tcl" in tok for tok in spawned[1])
    assert finished.forensics and "单线程续跑" in finished.forensics.get("heap_crash_fallback", "")
    await reg.close()


@pytest.mark.asyncio
async def test_batch_job_skips_retry_when_bit_already_saved_before_dcp_crash(tmp_path):
    reg = BatchJobRegistry(jobs_dir=tmp_path / "jobs")
    spawned: list[list[str]] = []

    async def fake_spawn(cmd, cwd, env, stdout_path=None, stderr_path=None):
        spawned.append(list(cmd))
        # 找到 -log 参数并写入 bit_ready 标记
        log_idx = cmd.index("-log") + 1
        log_p = Path(cmd[log_idx])

        def _write_log():
            log_p.write_text("OTTER_FLOW: bit_ready=1 (pre-dcp)\n", encoding="utf-8")

        return _FakeProc(3221226356, 41000, on_wait=_write_log)

    viv_bin = "C:/Xilinx/Vivado/2024.2/bin/vivado.bat"
    with (
        patch.object(reg, "_spawn_process", side_effect=fake_spawn),
        patch("vivado_mcp.batch_jobs.find_vivado", return_value=viv_bin),
        patch("vivado_mcp.batch_jobs.get_vivado_version", return_value="2024.2"),
        patch(
            "vivado_mcp.batch_jobs.query_windows_crash_events",
            return_value=("skipped", "", "", []),
        ),
    ):
        job = await reg.start_batch_tcl(
            tcl_content="puts hi\n",
            heap_crash_retry_tcl="puts should_not_run\n",
        )
        finished, _ = await reg.wait_job(job.job_id, timeout_seconds=10)
    assert len(spawned) == 1  # 未重跑
    assert finished.forensics and "落盘" in finished.forensics.get("heap_crash_fallback", "")
    await reg.close()


def test_run_batch_cli_print_tcl_with_fast_fallback_and_incr(tmp_path, capsys):
    xpr = _write_minimal_xpr(tmp_path)
    rc = run_batch_main(
        [
            "--flow",
            "xpr_build",
            "--xpr",
            str(xpr),
            "--from",
            "impl",
            "--incremental",
            "auto",
            "--route-mode",
            "fast_fallback",
            "--route-threads",
            "4",
            "--print-tcl",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "route_mode=fast_fallback threads=4" in out
    assert "otter_ref_dcp" in out


# ---- Block 1: remote_bridge + Console + MCP tests ----


def test_remote_hosts_missing_config_is_graceful(tmp_path):
    res = rb.list_remote_hosts(config_path=tmp_path / "missing.json")
    assert res["configured"] is False
    assert res["hosts"] == []
    assert "remote-hosts.example.json" in res["example_path"]


def test_remote_bridge_probe_submit_refresh_fetch_end_to_end(tmp_path):
    cfg_path = _write_remote_config(tmp_path / "hosts.json")
    store_path = tmp_path / "remote_builds.json"
    xpr = _write_minimal_xpr(tmp_path)

    # 1. list & probe
    hosts = rb.list_remote_hosts(config_path=cfg_path)
    assert hosts["configured"] is True
    assert hosts["hosts"][0]["name"] == "linux7950x"
    assert hosts["hosts"][0]["max_jobs"] == 4

    with patch.object(
        rcore,
        "probe_host",
        return_value={
            "HOST": "7950x-box",
            "WORK_ROOT_EXISTS": "yes",
            "WORK_ROOT_WRITABLE": "yes",
            "DISK_AVAILABLE_KIB": str(200 * 1024 * 1024),
            "VIVADO_VERSION_LINE": "Vivado v2024.2 (64-bit)",
        },
    ):
        probe = rb.probe_remote_host("linux7950x", config_path=cfg_path)
    assert probe["ok"] is True
    assert probe["disk_free_gib"] == 200.0
    assert rb.list_remote_hosts(config_path=cfg_path)["hosts"][0]["last_probe"]["ok"] is True

    # 2. preflight blocks missing source BEFORE SSH submit
    bad_xpr = _write_minimal_xpr(tmp_path / "bad", missing_src=True)
    blocked = rb.submit_remote_xpr_build(
        "linux7950x", bad_xpr, config_path=cfg_path, store_path=store_path
    )
    assert blocked.get("status") == "preflight_blocked"

    # 3. submit valid project
    fake_info = rcore.ProjectInfo(
        root=xpr.parent,
        xpr=xpr,
        srcs=xpr.parent / "PRJ_DEMO.srcs",
        name="PRJ_DEMO",
        vivado_version="2024.2",
        part="xczu7ev-ffvc1156-2-i",
        top="top",
        source_file_count=1,
        source_tree_sha256="abc",
        referenced_file_count=1,
        generated_reference_count=0,
    )
    fake_handle = rcore.BuildHandle("linux7950x", "PRJ_DEMO", "20261210T230000-deadbeef", "ws1")
    fake_sub = rcore.BuildSubmission(
        info=fake_info,
        handle=fake_handle,
        jobs=4,
        probe={},
        verify_output="OK",
        launch_output="LAUNCHED",
        options=rcore.BuildOptions("bitstream"),
    )
    with (
        patch.object(rcore, "workspace_lease", return_value=contextlib.nullcontext()),
        patch.object(rcore, "submit_remote_build", return_value=fake_sub),
    ):
        sub_res = rb.submit_remote_xpr_build(
            "linux7950x",
            xpr,
            workspace="ws1",
            target="bitstream",
            config_path=cfg_path,
            store_path=store_path,
        )
    assert sub_res["ok"] is True
    assert sub_res["handle"] == str(fake_handle)

    # 4. console payload includes tracked remote job offline
    h_info, c_jobs, _roots, _raw = rb.build_console_remote_payload(
        config_path=cfg_path, store_path=store_path, trigger_bg_poll=False
    )
    assert h_info["active_builds"] == 1
    assert len(c_jobs) == 1
    assert c_jobs[0]["is_remote_host"] is True
    assert c_jobs[0]["remote_host"] == "linux7950x"
    assert c_jobs[0]["status"] == "running"

    # 5. refresh status & logs
    with (
        patch.object(
            rcore,
            "get_build_status",
            return_value={
                "STATE": "SUCCEEDED",
                "RUNNER_PID": "1234",
                "EXIT_CODE": "0",
                "BUILD_RESULT": "SUCCEEDED",
                "LAST_MARKER": "REMOTE_BUILD_DONE bitstream",
            },
        ),
        patch.object(
            rcore,
            "ssh_bash",
            return_value="Phase 5 Rip-up And Reroute\nroute_design completed\n",
        ),
    ):
        ref_res = rb.refresh_remote_build(
            str(fake_handle), config_path=cfg_path, store_path=store_path
        )
    assert ref_res["status"] == "completed"
    assert "route_design completed" in ref_res["current_phase"]

    # 6. fetch artifacts and parse timing/utilization
    out_art = tmp_path / "fetched" / "artifacts"
    out_art.mkdir(parents=True)
    (out_art / "top.bit").write_bytes(b"\x00\x01")
    (out_art / "build_info.txt").write_text("build_target=bitstream\n", encoding="utf-8")
    (out_art / "timing_summary.rpt").write_text(
        "Design Timing Summary\n"
        "WNS(ns) TNS(ns) TNS Failing Endpoints TNS Total Endpoints "
        "WHS(ns) THS(ns) THS Failing Endpoints THS Total Endpoints "
        "WPWS(ns) TPWS(ns) TPWS Failing Endpoints TPWS Total Endpoints\n"
        "  0.245   0.000   0   1200   0.015   0.000   0   1200   "
        "1.000   0.000   0   100\n"
        "All user specified timing constraints are met.\n",
        encoding="utf-8",
    )
    with (
        patch.object(rcore, "workspace_lease", return_value=contextlib.nullcontext()),
        patch.object(
            rcore,
            "fetch_remote_build",
            return_value=rcore.FetchResult(None, "", None, out_art.parent),
        ),
    ):
        f_res = rb.fetch_remote_artifacts(
            str(fake_handle),
            output_dir=tmp_path / "fetched",
            config_path=cfg_path,
            store_path=store_path,
        )
    assert f_res["ok"] is True
    assert f_res["artifacts_dir"] == str(out_art)
    assert f_res["timing"]["wns"] == pytest.approx(0.245)
    assert "top.bit" in f_res["artifacts"]

    # Multi-target nested artifacts report distinct relative paths under artifacts_dir
    for sub in ("k7_160t", "k7_325t"):
        (out_art / sub).mkdir(parents=True, exist_ok=True)
        (out_art / sub / "hw.bit").write_bytes(b"\x01")
        (out_art / sub / "audit_summary.rpt").write_text("ok\n", encoding="utf-8")
    with (
        patch.object(rcore, "workspace_lease", return_value=contextlib.nullcontext()),
        patch.object(
            rcore,
            "fetch_remote_build",
            return_value=rcore.FetchResult(None, "", None, out_art.parent),
        ),
    ):
        f_multi = rb.fetch_remote_artifacts(
            str(fake_handle),
            output_dir=tmp_path / "fetched",
            config_path=cfg_path,
            store_path=store_path,
        )
    assert f_multi["artifacts_dir"] == str(out_art)
    assert "k7_160t/hw.bit" in f_multi["artifacts"]
    assert "k7_325t/hw.bit" in f_multi["artifacts"]
    assert "k7_160t/audit_summary.rpt" in f_multi["artifacts"]
    assert len(f_multi["artifacts"]) == len(set(f_multi["artifacts"]))


@pytest.mark.asyncio
async def test_console_http_validation_and_actions_and_mcp_remote_build(tmp_path, monkeypatch):
    # console_http validation
    valid = _validate_action_payload(
        {
            "action": "remote_submit",
            "host": "linux7950x",
            "path": "E:/proj",
            "target": "bitstream",
            "jobs": 4,
        }
    )
    assert valid["action"] == "remote_submit" and valid["jobs"] == 4
    with pytest.raises(ValueError):
        _validate_action_payload({"action": "remote_probe", "host": 123})

    cfg_path = _write_remote_config(tmp_path / "hosts.json")
    monkeypatch.setenv("OTTER_VIVADO_REMOTE_CONFIG", str(cfg_path))
    app_ctx = AppContext(
        session_manager=SessionManager(vivado_path=""),
        batch_jobs=BatchJobRegistry(jobs_dir=tmp_path / "jobs"),
    )

    state, _, _ = await collect_console_state(app_ctx)
    assert state["remote_hosts"]["configured"] is True
    assert state["remote_hosts"]["hosts"][0]["name"] == "linux7950x"

    with patch.object(
        rcore,
        "probe_host",
        return_value={
            "HOST": "7950x",
            "WORK_ROOT_EXISTS": "yes",
            "WORK_ROOT_WRITABLE": "yes",
            "DISK_AVAILABLE_KIB": str(100 * 1024 * 1024),
            "VIVADO_VERSION_LINE": "Vivado v2024.2",
        },
    ):
        msg, payload = await execute_console_action(
            app_ctx, action="remote_probe", host="linux7950x"
        )
    assert "在线" in msg and payload["probe"]["ok"] is True

    # MCP remote_build tool
    hosts_json = json.loads(await mcp_remote_build(action="hosts"))
    assert hosts_json["configured"] is True

    # run_batch_tcl(xpr_build={xpr, host}) delegates to remote submit
    xpr = _write_minimal_xpr(tmp_path)
    with patch(
        "vivado_mcp.tools.batch_tools.submit_remote_xpr_build",
        return_value={"ok": True, "handle": "linux7950x/ws/PRJ_DEMO/b1", "host": "linux7950x"},
    ) as mock_sub:
        out_json = json.loads(
            await run_batch_tcl(
                xpr_build={"xpr": str(xpr), "host": "linux7950x", "incremental": "auto"}
            )
        )
    assert out_json["ok"] is True
    assert out_json["handle"] == "linux7950x/ws/PRJ_DEMO/b1"
    assert mock_sub.call_args.kwargs["reference"] == "auto"

    await app_ctx.batch_jobs.close()


def test_remote_named_tool_profiles_and_env_validation(tmp_path):
    cfg = {
        "schema_version": 1,
        "hosts": {
            "build-host": {
                "ssh_alias": "build-host",
                "scheduler": "nohup",
                "work_root": "/srv/vivado-builds",
                "max_jobs": 8,
                "max_parallel_builds": 1,
                "warn_free_gib": 150,
                "min_free_gib": 80,
                "tools": {
                    "vivado": {
                        "2024.2": "/opt/amd/Vivado/2024.2",
                        "2022.1-fmk230t": {
                            "root": "/opt/fmsh/Vivado/2022.1-230t",
                            "version": "2022.1",
                            "env": {"FMSH_HWDT_PATH": "/opt/fmsh/hwdt"},
                        },
                    },
                    "petalinux": {},
                },
            }
        },
    }
    p = tmp_path / "hosts.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    loaded = rcore.load_config(p)
    prof = rcore.get_profile(loaded, "build-host")
    root, ver, env = rcore.resolve_remote_tool(
        prof, "2022.1-fmk230t", expected_version="2022.1"
    )
    assert root.endswith("2022.1-230t")
    assert ver == "2022.1"
    assert env == {"FMSH_HWDT_PATH": "/opt/fmsh/hwdt"}

    with pytest.raises(rcore.CliError, match="incompatible"):
        rcore.resolve_remote_tool(prof, "2022.1-fmk230t", expected_version="2024.2")

    # Invalid env variable name rejected
    bad_prof = json.loads(json.dumps(prof))
    bad_prof["tools"]["vivado"]["2022.1-bad"] = {
        "root": "/opt/bad",
        "env": {"BAD;KEY": "1"},
    }
    with pytest.raises(rcore.CliError, match="env variable name"):
        rcore.validate_host_profile("build-host", bad_prof)


def test_remote_memory_guard_auto_cap_and_oom_block():
    prof = {"max_jobs": 8}
    # 30.5 GiB RAM + 8 GiB Swap running 7EV -> auto-cap to 4 + swap warning
    probe_tight = {
        "MEM_KIB": str(int(30.5 * 1024 * 1024)),
        "MEM_AVAILABLE_KIB": str(26 * 1024 * 1024),
        "SWAP_TOTAL_KIB": str(8 * 1024 * 1024),
        "SWAP_FREE_KIB": str(8 * 1024 * 1024),
    }
    guard = rcore.evaluate_remote_memory_guard(
        probe_tight, prof, part="xczu7ev-ffvc1156-2-i", requested_jobs=None
    )
    assert guard["tier"] == "heavy"
    assert guard["blocked"] is False
    assert guard["recommended_max_jobs"] == 4
    assert guard["effective_jobs"] == 4
    assert any("Swap" in w for w in guard["warnings"])

    # Critically low RAM+Swap -> blocked
    probe_oom = {
        "MEM_KIB": str(32 * 1024 * 1024),
        "MEM_AVAILABLE_KIB": str(2 * 1024 * 1024),
        "SWAP_TOTAL_KIB": str(2 * 1024 * 1024),
        "SWAP_FREE_KIB": str(1 * 1024 * 1024),
    }
    guard_oom = rcore.evaluate_remote_memory_guard(
        probe_oom, prof, part="xczu7ev-ffvc1156-2-i", requested_jobs=None
    )
    assert guard_oom["blocked"] is True
    assert "OOM" in guard_oom["block_reason"]


@pytest.mark.asyncio
async def test_remote_build_mcp_run_tcl_inline_and_console_tracking(tmp_path, monkeypatch):
    cfg_path = _write_remote_config(tmp_path / "hosts.json")
    store_path = tmp_path / "remote_builds.json"
    monkeypatch.setenv("OTTER_VIVADO_REMOTE_CONFIG", str(cfg_path))
    script_dir = tmp_path / "sweep"
    script_dir.mkdir()
    tcl_file = script_dir / "build_160t.tcl"
    tcl_file.write_text("puts hello\n", encoding="utf-8")

    fake_info, _ = rcore.build_inline_tcl_job_info(
        tcl_file=tcl_file,
        vivado_version="2024.2",
        name="sweep-160t",
        arguments=["--mode", "m3"],
        part="xc7k160tffg676-2",
    )
    fake_handle = rcore.BuildHandle(
        "linux7950x", "sweep-160t", "20261214T140000-12345678", "ws-tcl"
    )
    fake_sub = rcore.BuildSubmission(
        info=fake_info,
        handle=fake_handle,
        jobs=4,
        probe={"VIVADO_PROFILE": "2024.2"},
        verify_output="SOURCE_TRANSFER=native_tcl_ssh",
        launch_output="RUNNER_PID=999",
        options=rcore.BuildOptions("script"),
    )

    with (
        patch.object(rcore, "workspace_lease", return_value=contextlib.nullcontext()),
        patch.object(rcore, "submit_remote_tcl_job", return_value=fake_sub) as mock_tcl,
    ):
        res = rb.submit_remote_tcl_build(
            "linux7950x",
            tcl_file=tcl_file,
            name="sweep-160t",
            arguments=["--mode", "m3"],
            part="xc7k160tffg676-2",
            workspace="ws-tcl",
            goal="160T M3 sweep",
            config_path=cfg_path,
            store_path=store_path,
        )
    assert res["ok"] is True
    assert res["target"] == "script"
    assert res["handle"] == str(fake_handle)
    assert mock_tcl.called

    _, c_jobs, _, _ = rb.build_console_remote_payload(
        config_path=cfg_path, store_path=store_path, trigger_bg_poll=False
    )
    assert len(c_jobs) == 1
    assert c_jobs[0]["job_role"] == "tcl_script"
    assert "Linux Tcl" in c_jobs[0]["script_label"]

    with patch(
        "vivado_mcp.tools.batch_tools.submit_remote_tcl_build",
        return_value={"ok": True, "handle": str(fake_handle), "target": "script"},
    ) as mock_mcp_tcl:
        mcp_out = json.loads(
            await mcp_remote_build(
                action="run_tcl",
                host="linux7950x",
                options={
                    "tcl_file": str(tcl_file),
                    "name": "sweep-160t",
                    "part": "xc7k160tffg676-2",
                },
            )
        )
    assert mcp_out["ok"] is True
    assert mcp_out["target"] == "script"
    assert mock_mcp_tcl.called


def test_hw_server_vendor_and_version_conflict_detection():
    from vivado_mcp.system_telemetry import check_hw_server_conflict, classify_toolchain_identity

    assert classify_toolchain_identity(r"C:\Xilinx\Vivado\2024.2\bin\vivado.bat") == {
        "vendor": "amd_xilinx",
        "version": "2024.2",
    }
    assert classify_toolchain_identity(r"D:\FMSH\Vivado\2022.1\bin\hw_server.exe") == {
        "vendor": "fmsh",
        "version": "2022.1",
    }

    running_fmsh = [
        {
            "pid": 4321,
            "name": "hw_server.exe",
            "exe_path": r"D:\FMSH\Vivado\2022.1\bin\unwrapped\win64.o\hw_server.exe",
            "vendor": "fmsh",
            "version": "2022.1",
            "ports": [3121],
            "command_hint": "hw_server.exe",
        }
    ]
    c_vendor = check_hw_server_conflict(
        r"C:\Xilinx\Vivado\2024.2\bin\vivado.bat",
        "localhost:3121",
        hw_servers=running_fmsh,
    )
    assert c_vendor["conflict"] is True
    assert "4321" in c_vendor["message"]
    assert "不会自动终止" in c_vendor["hint"]

    # Different port -> no conflict
    c_other_port = check_hw_server_conflict(
        r"C:\Xilinx\Vivado\2024.2\bin\vivado.bat",
        "localhost:3122",
        hw_servers=running_fmsh,
    )
    assert c_other_port["conflict"] is False

    # Same vendor & version -> no conflict
    c_same = check_hw_server_conflict(
        r"D:\FMSH\Vivado\2022.1\bin\vivado.bat",
        "127.0.0.1:3121",
        hw_servers=running_fmsh,
    )
    assert c_same["conflict"] is False


# ---- Block 3: default_host, remote run_ooc_synth & SMB auto-fallback tests ----


def test_default_host_and_default_vivado_profile_config_validation(tmp_path, monkeypatch):
    cfg_path = tmp_path / "hosts.json"
    cfg_data = {
        "schema_version": 1,
        "default_host": "build-host",
        "hosts": {
            "build-host": {
                "ssh_alias": "build-host",
                "scheduler": "nohup",
                "work_root": "/srv/vivado-builds",
                "max_jobs": 8,
                "max_parallel_builds": 1,
                "warn_free_gib": 30,
                "min_free_gib": 10,
                "default_vivado_profile": "2024.2",
                "tools": {
                    "vivado": {
                        "2024.2": "/opt/amd/Vivado/2024.2",
                        "2022.1": "/opt/fmsh/Vivado/2022.1",
                        "2022.1-325t": "/opt/fmsh/Vivado/2022.1-325t",
                    },
                    "petalinux": {},
                },
            }
        },
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    loaded = rcore.load_config(cfg_path)
    assert loaded["default_host"] == "build-host"

    hosts_info = rb.list_remote_hosts(config_path=cfg_path)
    assert hosts_info["default_host"] == "build-host"
    assert hosts_info["hosts"][0]["default_vivado_profile"] == "2024.2"

    # Without OTTER_VIVADO_REMOTE_CONFIG in pytest, default_host stays isolated (None)
    monkeypatch.delenv("OTTER_VIVADO_REMOTE_CONFIG", raising=False)
    assert rb.get_default_remote_host() is None
    # With OTTER_VIVADO_REMOTE_CONFIG set, default_host resolves cleanly
    monkeypatch.setenv("OTTER_VIVADO_REMOTE_CONFIG", str(cfg_path))
    assert rb.get_default_remote_host() == "build-host"

    # Invalid default_host rejected
    bad_cfg = tmp_path / "bad_host.json"
    bad_cfg.write_text(json.dumps({**cfg_data, "default_host": "ghost"}), encoding="utf-8")
    with pytest.raises(rcore.CliError, match="default_host"):
        rcore.load_config(bad_cfg)

    # Invalid default_vivado_profile rejected
    bad_prof = json.loads(json.dumps(cfg_data))
    bad_prof["hosts"]["build-host"]["default_vivado_profile"] = "2099.1"
    bad_prof_path = tmp_path / "bad_prof.json"
    bad_prof_path.write_text(json.dumps(bad_prof), encoding="utf-8")
    with pytest.raises(rcore.CliError, match="default_vivado_profile"):
        rcore.load_config(bad_prof_path)


def test_shared_smb_unreachable_auto_falls_back_to_ssh_scp(tmp_path):
    profile = {
        "ssh_alias": "build-host",
        "work_root": "/srv/vivado-builds",
        "max_jobs": 8,
        "max_parallel_builds": 1,
        "warn_free_gib": 30,
        "min_free_gib": 10,
        "shared": {
            "windows_root": "\\\\build-host\\share",
            "linux_root": "/srv/vivado-share",
        },
        "tools": {"vivado": {"2024.2": "/opt/amd/Vivado/2024.2"}, "petalinux": {}},
    }
    with patch("vivado_mcp.remote_build.core.socket.create_connection", side_effect=OSError("down")):
        assert rcore.is_shared_root_available(profile) is False

    tcl = tmp_path / "smoke.tcl"
    tcl.write_text("puts ok\n", encoding="utf-8")
    cfg = {"schema_version": 1, "hosts": {"build-host": profile}}
    with (
        patch("vivado_mcp.remote_build.core.is_shared_root_available", return_value=False),
        patch(
            "vivado_mcp.remote_build.core.check_build_host",
            return_value=(4, "/opt/amd/Vivado/2024.2", {"VIVADO_PROFILE": "2024.2"}),
        ),
        patch("vivado_mcp.remote_build.core.ssh_bash", return_value="SOURCE_TRANSFER=native_tcl_ssh\n") as m_ssh,
        patch("vivado_mcp.remote_build.core.scp_upload") as m_scp,
        patch("vivado_mcp.remote_build.core.launch_remote_build", return_value="RUNNER_PID=1\n") as m_launch,
    ):
        sub = rcore.submit_remote_tcl_job(cfg, host="build-host", workspace="ws1", tcl_file=tcl)
    assert m_scp.called
    assert m_ssh.called
    assert sub.probe.get("TRANSFER_MODE") == "ssh_fallback"
    # launch_remote_build receives profile without shared so run_vivado_build.sh creates .tar.gz
    assert "shared" not in m_launch.call_args.args[0]


def test_submit_remote_ooc_synth_stages_relative_tcl_and_filters_include_dirs(tmp_path):
    cfg_path = tmp_path / "hosts.json"
    cfg_data = {
        "schema_version": 1,
        "default_host": "build-host",
        "hosts": {
            "build-host": {
                "ssh_alias": "build-host",
                "scheduler": "nohup",
                "work_root": "/srv/vivado-builds",
                "max_jobs": 8,
                "max_parallel_builds": 1,
                "warn_free_gib": 30,
                "min_free_gib": 10,
                "default_vivado_profile": "2024.2",
                "tools": {
                    "vivado": {
                        "2024.2": "/opt/amd/Vivado/2024.2",
                        "2022.1": "/opt/fmsh/Vivado/2022.1",
                        "2022.1-325t": "/opt/fmsh/Vivado/2022.1-325t",
                    },
                    "petalinux": {},
                },
            }
        },
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    rtl_dir = tmp_path / "rtl"
    inc_dir = tmp_path / "inc"
    git_dir = inc_dir / ".git"
    rtl_dir.mkdir()
    git_dir.mkdir(parents=True)
    top_sv = rtl_dir / "demo_cnt.sv"
    top_sv.write_text("module demo_cnt(input logic clk, output logic q); always_ff @(posedge clk) q <= ~q; endmodule\n", encoding="utf-8")
    (inc_dir / "defs.vh").write_text("`define W 8\n", encoding="utf-8")
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (inc_dir / "huge.vcd").write_text("ignored\n", encoding="utf-8")

    captured: dict = {}

    def fake_submit_tcl(host, **kwargs):
        tcl_p = Path(kwargs["tcl_file"])
        captured["host"] = host
        captured["tool_profile"] = kwargs.get("tool_profile")
        captured["tcl_text"] = tcl_p.read_text(encoding="utf-8")
        captured["input_names"] = sorted(Path(p).name for p in kwargs.get("inputs", []))
        return {
            "ok": True,
            "execution_host": host,
            "handle": f"{host}/ooc-demo_cnt/ooc-demo_cnt/20261230T150000-12345678",
            "host": host,
            "workspace": "ooc-demo_cnt",
            "project": "ooc-demo_cnt",
            "vivado_version": "2024.2",
            "tool_profile": kwargs.get("tool_profile") or "2024.2",
            "target": "script",
            "jobs": 8,
            "state": "QUEUED",
            "still_running": True,
            "watch_cmd": "vivado-mcp watch --remote build-host/ooc-demo_cnt/ooc-demo_cnt/20261230T150000-12345678",
        }

    with patch.object(rb, "submit_remote_tcl_build", side_effect=fake_submit_tcl):
        res = rb.submit_remote_ooc_synth(
            "build-host",
            top="demo_cnt",
            part="xc7k325tffg676-2",
            files=[str(top_sv)],
            include_dirs=[str(inc_dir)],
            defines={"FAST": 1},
            generics={"WIDTH": 16},
            clock_port="clk",
            clock_period_ns=5.0,
            config_path=cfg_path,
            store_path=tmp_path / "store.json",
        )
    assert res["ok"] is True
    assert res["target"] == "ooc_synth"
    assert captured["tool_profile"] == "2024.2"
    assert "defs.vh" in captured["input_names"]
    assert "ooc_clock.xdc" in captured["input_names"]
    assert "HEAD" not in captured["input_names"]
    assert "huge.vcd" not in captured["input_names"]
    assert "synth_design -top demo_cnt -part xc7k325tffg676-2 -mode out_of_context" in captured["tcl_text"]
    assert 'FPGA_REMOTE_ARTIFACT_DIR' in captured["tcl_text"]

    # FMSH part auto-matches 2022.1-325t or 2022.1
    prof = cfg_data["hosts"]["build-host"]
    assert rb._select_remote_ooc_profile(prof, requested_profile=None, part="fmk230t8h-ffg676-2") == "2022.1"
    assert rb._select_remote_ooc_profile(prof, requested_profile=None, part="fm7k325t-ffg676-2") == "2022.1-325t"


@pytest.mark.asyncio
async def test_mcp_default_host_routing_for_ooc_and_xpr_build(tmp_path):
    from vivado_mcp.tools.batch_tools import run_ooc_synth

    top_sv = tmp_path / "top.sv"
    top_sv.write_text("module top(input logic a, output logic b); assign b = a; endmodule\n", encoding="utf-8")
    xpr = _write_minimal_xpr(tmp_path)

    # 1. run_ooc_synth auto-routes to default_host and returns completed metrics when wait=True
    with (
        patch("vivado_mcp.tools.batch_tools.get_default_remote_host", return_value="build-host"),
        patch(
            "vivado_mcp.tools.batch_tools.submit_remote_ooc_synth",
            return_value={
                "ok": True,
                "execution_host": "build-host",
                "handle": "build-host/ooc-top/ooc-top/20261230T150100-abcdef01",
                "state": "QUEUED",
                "still_running": True,
                "watch_cmd": "watch_cmd_stub",
            },
        ) as m_sub,
        patch(
            "vivado_mcp.tools.batch_tools.wait_remote_ooc_synth",
            return_value={
                "ok": True,
                "status": "completed",
                "execution_host": "build-host",
                "handle": "build-host/ooc-top/ooc-top/20261230T150100-abcdef01",
                "timing": {"wns": 1.25, "met": True},
                "utilization": {"lut": {"used": 12}},
            },
        ) as m_wait,
    ):
        raw = await run_ooc_synth(top="top", part="xc7k325tffg676-2", files=[str(top_sv)], wait=True)
    out = json.loads(raw)
    assert out["status"] == "completed"
    assert out["execution_host"] == "build-host"
    assert out["timing"]["wns"] == 1.25
    assert m_sub.called and m_wait.called

    # 2. Explicit host fails cleanly (no silent local fallback)
    with patch(
        "vivado_mcp.tools.batch_tools.submit_remote_ooc_synth",
        side_effect=rcore.CliError("SSH unreachable"),
    ):
        err_raw = await run_ooc_synth(
            top="top", part="xc7k325tffg676-2", files=[str(top_sv)], host="build-host"
        )
    assert "SSH unreachable" in json.loads(err_raw).get("error", "")

    # 3. run_batch_tcl(xpr_build) auto-routes when from='auto' and stays local when from='impl'
    with (
        patch("vivado_mcp.tools.batch_tools.get_default_remote_host", return_value="build-host"),
        patch(
            "vivado_mcp.tools.batch_tools.submit_remote_xpr_build",
            return_value={
                "ok": True,
                "execution_host": "build-host",
                "handle": "build-host/ws/PRJ_DEMO/20261230T150200-11223344",
                "still_running": True,
                "watch_cmd": "watch_cmd_xpr",
            },
        ) as m_xpr_rem,
    ):
        res_auto = json.loads(
            await run_batch_tcl(xpr_build={"xpr": str(xpr), "from": "auto", "to_step": "synth"})
        )
    assert res_auto["execution_host"] == "build-host"
    assert res_auto["still_running"] is True
    assert "next_poll_hint" in res_auto
    assert m_xpr_rem.called

    # 4. remote_build(action='probe', host='') falls back to default_host
    with (
        patch("vivado_mcp.tools.batch_tools.get_default_remote_host", return_value="build-host"),
        patch(
            "vivado_mcp.tools.batch_tools.probe_remote_host",
            return_value={"host": "build-host", "ok": True},
        ) as m_probe,
    ):
        p_out = json.loads(await mcp_remote_build(action="probe"))
    assert p_out["host"] == "build-host"
    assert m_probe.call_args.args[0] == "build-host"


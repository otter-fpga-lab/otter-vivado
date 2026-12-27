"""Regression tests for power/congestion parsers, remote cancel, lease init, and watch --remote."""

from __future__ import annotations

import contextlib
import json
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

from vivado_mcp import remote_bridge as rb
from vivado_mcp.analysis.power_congestion_parser import (
    format_congestion_report,
    format_power_report,
    is_congestion_report_text,
    is_power_report_text,
    parse_congestion_report,
    parse_power_report,
)
from vivado_mcp.remote_build import core as rcore
from vivado_mcp.tools.batch_tools import remote_build as mcp_remote_build
from vivado_mcp.tools.report_tools import get_utilization_report
from vivado_mcp.watch_cli import run_watch_cli_async

_SAMPLE_POWER_RPT = (
    "| Tool Version     : Vivado v.2024.2 (lin64)\r\n"
    "| Design           : DEMO_TOP\r\n"
    "| Device           : xc7k325tifbg676-2L\r\n"
    "| Design State     : routed\r\n"
    "Power Report\r\n"
    "Table of Contents\r\n"
    "3. Detailed Reports\r\n"
    "3.1 By Hierarchy\r\n"
    "1. Summary\r\n"
    "----------\r\n"
    "+--------------------------+--------------+\r\n"
    "| Total On-Chip Power (W)  | 3.302        |\r\n"
    "| Dynamic (W)              | 3.144        |\r\n"
    "| Device Static (W)        | 0.158        |\r\n"
    "| Effective TJA (C/W)      | 1.9          |\r\n"
    "| Max Ambient (C)          | 93.8         |\r\n"
    "| Junction Temperature (C) | 31.2         |\r\n"
    "| Confidence Level         | Low          |\r\n"
    "| Simulation Activity File | ---          |\r\n"
    "| Design Nets Matched      | NA           |\r\n"
    "+--------------------------+--------------+\r\n"
    "1.1 On-Chip Components\r\n"
    "----------------------\r\n"
    "+--------------------------+-----------+----------+-----------+-----------------+\r\n"
    "| On-Chip                  | Power (W) | Used     | Available | Utilization (%) |\r\n"
    "+--------------------------+-----------+----------+-----------+-----------------+\r\n"
    "| Clocks                   |     0.559 |       37 |       --- |             --- |\r\n"
    "| Slice Logic              |     0.332 |   274228 |       --- |             --- |\r\n"
    "|   LUT as Logic           |     0.274 |    97735 |    203800 |           47.96 |\r\n"
    "| DSPs                     |     0.366 |      519 |       840 |           61.79 |\r\n"
    "| Static Power             |     0.158 |          |           |                 |\r\n"
    "| Total                    |     3.302 |          |           |                 |\r\n"
    "+--------------------------+-----------+----------+-----------+-----------------+\r\n"
    "3.1 By Hierarchy\r\n"
    "----------------\r\n"
    "+----------------------------------+-----------+\r\n"
    "| Name                             | Power (W) |\r\n"
    "+----------------------------------+-----------+\r\n"
    "| DEMO_TOP                         |     3.144 |\r\n"
    "|   cameralink_tx_U0               |     0.201 |\r\n"
    "|     phy_U0                       |     0.192 |\r\n"
    "|   isp_core_U0                    |     1.120 |\r\n"
    "|   minor_U0                       |    <0.001 |\r\n"
    "+----------------------------------+-----------+\r\n"
)

_SAMPLE_CONG_LOG = (
    "INFO: [Place 30-487] The packing of instances into the device could not be obeyed.\r\n"
    "ERROR: [Place 30-487] The packing of instances into SLICEM could not be obeyed.\r\n"
    "|           | Global Congestion | Short Congestion  |\r\n"
    "| Direction | Region Size       | Region Size       |\r\n"
    "|___________|___________________|___________________|\r\n"
    "|      North|              32x32|              16x16|\r\n"
    "|      South|              16x16|                8x8|\r\n"
    "|       East|                8x8|                8x8|\r\n"
    "|       West|              32x32|              16x16|\r\n"
    "Number of Nodes with overlaps = 42\r\n"
)


def _write_remote_config(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "hosts": {
                    "fpga-lab": {
                        "ssh_alias": "fpga-lab",
                        "scheduler": "nohup",
                        "work_root": "/srv/vivado-builds",
                        "max_jobs": 4,
                        "max_parallel_builds": 1,
                        "warn_free_gib": 30,
                        "min_free_gib": 10,
                        "tools": {"vivado": {"2024.2": "/opt/amd/Vivado/2024.2"}, "petalinux": {}},
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def test_power_and_congestion_parsers_with_crlf_and_toc_skip() -> None:
    assert is_power_report_text(_SAMPLE_POWER_RPT) is True
    assert is_congestion_report_text(_SAMPLE_POWER_RPT) is False

    pdata = parse_power_report(_SAMPLE_POWER_RPT)
    assert pdata["header"]["design"] == "DEMO_TOP"
    assert pdata["summary"]["total_w"] == pytest.approx(3.302)
    assert pdata["summary"]["dynamic_w"] == pytest.approx(3.144)
    assert pdata["summary"]["static_w"] == pytest.approx(0.158)
    assert pdata["summary"]["confidence_level"] == "Low"
    assert pdata["top_modules"][0]["name"] == "isp_core_U0"
    assert pdata["top_modules"][0]["power_w"] == pytest.approx(1.120)
    ptxt = format_power_report(pdata)
    assert "Vectorless" in ptxt
    assert "isp_core_U0" in ptxt
    assert "Clocks" in ptxt

    assert is_congestion_report_text(_SAMPLE_CONG_LOG) is True
    cdata = parse_congestion_report(_SAMPLE_CONG_LOG)
    assert len(cdata["directions"]) == 4
    assert cdata["directions"][0]["global_region"] == "32x32"
    assert len(cdata["place_30_487_errors"]) == 1
    assert cdata["overlap_lines"] == ["Number of Nodes with overlaps = 42"]
    ctxt = format_congestion_report(cdata)
    assert "SLICEM" in ctxt
    assert "严重热点" in ctxt


@pytest.mark.asyncio
async def test_get_utilization_report_auto_dispatches_power_and_congestion(tmp_path: Path) -> None:
    pwr = tmp_path / "power.rpt"
    pwr.write_text(_SAMPLE_POWER_RPT, encoding="utf-8")
    p_out = await get_utilization_report(rpt_path=str(pwr))
    assert "Vivado 功耗报告摘要" in p_out
    assert "isp_core_U0" in p_out

    clog = tmp_path / "impl_runme.log"
    clog.write_text(_SAMPLE_CONG_LOG, encoding="utf-8")
    c_out = await get_utilization_report(rpt_path=str(clog))
    assert "拥塞与切片打包诊断" in c_out
    assert "Place 30-487" in c_out


def test_remote_submit_tcl_initializes_workspace_lease_and_returns_watch_cmd(
    tmp_path: Path,
) -> None:
    cfg_path = _write_remote_config(tmp_path / "hosts.json")
    store_path = tmp_path / "remote_builds.json"
    tcl_file = tmp_path / "run.tcl"
    tcl_file.write_text("puts ok\n", encoding="utf-8")

    fake_info = rcore.TclJobInfo(
        manifest=tmp_path / "job.json",
        root=tmp_path,
        name="demo-tcl",
        vivado_version="2024.2",
        entry=tcl_file,
        files=(tcl_file,),
        arguments=(),
        required_outputs=(),
        reports={},
        source_identity={},
    )
    fake_handle = rcore.BuildHandle("fpga-lab", "demo-tcl", "20261216T010203-abcdef01", "ws-demo")
    fake_sub = rcore.BuildSubmission(
        info=fake_info,
        handle=fake_handle,
        jobs=4,
        probe={"VIVADO_PROFILE": "2024.2"},
        verify_output="OK",
        launch_output="RUNNER_PID=100",
        options=rcore.BuildOptions("script"),
    )

    lease_calls: list[tuple[str, bool]] = []

    @contextlib.contextmanager
    def _fake_lease(_profile, ws, *, initialize=False):
        lease_calls.append((ws, initialize))
        yield

    with (
        patch.object(rcore, "workspace_lease", side_effect=_fake_lease),
        patch.object(rcore, "submit_remote_tcl_job", return_value=fake_sub),
    ):
        res = rb.submit_remote_tcl_build(
            "fpga-lab",
            tcl_file=tcl_file,
            workspace="ws-demo",
            config_path=cfg_path,
            store_path=store_path,
        )
    assert lease_calls == [("ws-demo", True)]
    assert "watch --remote fpga-lab/ws-demo/demo-tcl/20261216T010203-abcdef01" in res["watch_cmd"]


@pytest.mark.asyncio
async def test_remote_build_cancel_lines_alias_and_manifest_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_remote_config(tmp_path / "hosts.json")
    store_path = tmp_path / "remote_builds.json"
    monkeypatch.setenv("OTTER_VIVADO_REMOTE_CONFIG", str(cfg_path))
    monkeypatch.setattr(rb, "default_remote_store_path", lambda: store_path)

    # submit with .json redirects clearly to run_tcl
    err_json = json.loads(
        await mcp_remote_build(action="submit", host="fpga-lab", project="job.json")
    )
    assert "run_tcl" in err_json["error"]

    # logs accepts options.lines alias
    with patch(
        "vivado_mcp.tools.batch_tools.read_remote_build_logs",
        return_value={"handle": "h", "tail_lines": 120, "lines": []},
    ) as mock_logs:
        logs_res = json.loads(
            await mcp_remote_build(
                action="logs",
                handle="fpga-lab/ws/proj/20261216T010203-abcdef01",
                options={"lines": 120},
            )
        )
    assert logs_res["tail_lines"] == 120
    assert mock_logs.call_args.kwargs["tail_lines"] == 120

    # cancel action updates state to CANCELLED
    handle = "fpga-lab/ws/proj/20261216T010203-abcdef01"
    with (
        patch.object(rcore, "workspace_lease", return_value=contextlib.nullcontext()),
        patch.object(
            rcore,
            "cancel_remote_build",
            return_value={"STATE": "CANCELLED", "ALREADY_TERMINAL": "0", "KILLED": "1"},
        ),
    ):
        cancel_res = json.loads(await mcp_remote_build(action="cancel", handle=handle))
    assert cancel_res["ok"] is True
    assert cancel_res["state"] == "CANCELLED"
    assert cancel_res["status"] == "cancelled"
    assert cancel_res["killed"] is True


def test_cancel_remote_build_script_and_workspace_marker_in_core() -> None:
    profile = {"ssh_alias": "fpga-lab", "work_root": "/srv/vivado-builds"}
    handle = rcore.BuildHandle("fpga-lab", "proj", "20261216T010203-abcdef01", "ws1")
    captured: list[str] = []

    def _fake_ssh(_prof, script, **_kw):
        captured.append(script)
        return "STATE=CANCELLED\nALREADY_TERMINAL=0\nKILLED=1\n"

    with patch.object(rcore, "ssh_bash", side_effect=_fake_ssh):
        res = rcore.cancel_remote_build(profile, handle)
    assert res["STATE"] == "CANCELLED"
    assert ".fpga-remote-work" in captured[0]
    assert "pkill -TERM -P" in captured[0]
    assert "CANCELLED" in captured[0]


@pytest.mark.asyncio
async def test_watch_cli_remote_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    handle = "fpga-lab/ws/proj/20261216T010203-abcdef01"

    def _args(**overrides) -> Namespace:
        base = {
            "job": None,
            "run_dir": None,
            "xpr": None,
            "remote_handle": handle,
            "timeout": "10",
            "poll_seconds": 0,
            "quiet": True,
            "pretty": False,
        }
        base.update(overrides)
        return Namespace(**base)

    with patch(
        "vivado_mcp.remote_bridge.refresh_remote_build",
        return_value={
            "handle": handle,
            "state": "SUCCEEDED",
            "status": "completed",
            "current_phase": "远端构建完成",
            "elapsed_sec": 12.3,
            "fetched_dir": "",
            "exit_code": 0,
        },
    ):
        rc_ok = await run_watch_cli_async(_args())
    assert rc_ok == 0
    assert json.loads(capsys.readouterr().out)["state"] == "SUCCEEDED"

    with patch(
        "vivado_mcp.remote_bridge.refresh_remote_build",
        return_value={
            "handle": handle,
            "state": "SUCCEEDED",
            "status": "completed",
            "current_phase": "远端构建完成",
            "elapsed_sec": 8.0,
            "fetched_dir": "",
            "exit_code": 0,
        },
    ):
        rc_auto = await run_watch_cli_async(_args(timeout="auto"))
    assert rc_auto == 0
    assert json.loads(capsys.readouterr().out)["state"] == "SUCCEEDED"

    with patch(
        "vivado_mcp.remote_bridge.refresh_remote_build",
        return_value={
            "handle": handle,
            "state": "CANCELLED",
            "status": "cancelled",
            "current_phase": "远端构建已取消",
            "elapsed_sec": 3.0,
            "fetched_dir": "",
            "exit_code": None,
        },
    ):
        rc_cancel = await run_watch_cli_async(_args())
    assert rc_cancel == 2
    assert json.loads(capsys.readouterr().out)["state"] == "CANCELLED"

    with patch(
        "vivado_mcp.remote_bridge.refresh_remote_build",
        return_value={
            "handle": handle,
            "state": "RUNNING",
            "status": "running",
            "current_phase": "Phase 4",
            "elapsed_sec": 5.0,
            "fetched_dir": "",
            "exit_code": None,
        },
    ):
        rc_to = await run_watch_cli_async(_args(timeout="1"))
    assert rc_to == 4
    assert json.loads(capsys.readouterr().out)["state"] == "TIMEOUT"


@pytest.mark.asyncio
async def test_mcp_remote_build_fetch_and_cancel_dispatch(tmp_path: Path) -> None:
    from vivado_mcp.tools import batch_tools

    handle = "fpga-lab/ws/proj/20261226T120000-abcdef01"
    out_dir = str(tmp_path / "out")

    with (
        patch.object(
            batch_tools,
            "fetch_remote_artifacts",
            return_value={"ok": True, "handle": handle, "fetched_dir": out_dir},
        ) as mock_fetch,
        patch.object(
            batch_tools,
            "cancel_remote_build_job",
            return_value={"ok": True, "handle": handle, "state": "CANCELLED"},
        ) as mock_cancel,
    ):
        fetch_json = json.loads(
            await batch_tools.remote_build(
                action="fetch", handle=handle, options={"output_dir": out_dir}
            )
        )
        assert fetch_json["ok"] is True
        assert fetch_json["fetched_dir"] == out_dir
        mock_fetch.assert_called_once_with(handle, output_dir=out_dir)
        mock_cancel.assert_not_called()

        # Also accepts dest alias and reports unrecognized option keys instead of silently dropping
        mock_fetch.reset_mock()
        dest_dir = str(tmp_path / "dest_alias")
        fetch_alias = json.loads(
            await batch_tools.remote_build(
                action="fetch",
                handle=handle,
                options={"dest": dest_dir, "bogus_opt": 1},
            )
        )
        assert fetch_alias["ok"] is True
        assert fetch_alias["ignored_options"] == ["bogus_opt"]
        mock_fetch.assert_called_once_with(handle, output_dir=dest_dir)

        cancel_json = json.loads(
            await batch_tools.remote_build(action="cancel", handle=handle)
        )
        assert cancel_json["ok"] is True
        assert cancel_json["state"] == "CANCELLED"
        mock_cancel.assert_called_once_with(handle)


def test_remote_core_passes_create_no_window_and_missing_dir_exit_44() -> None:
    import subprocess
    import sys

    fake_cp = subprocess.CompletedProcess(["ssh"], 0, stdout=b"ok\n", stderr=b"")
    with (
        patch.object(rcore.sys, "platform", "win32"),
        patch.object(rcore.subprocess, "run", return_value=fake_cp) as mock_run,
    ):
        rcore.run_process(["ssh", "fpga-lab"], stream=False)
    expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if sys.platform == "win32":
        assert mock_run.call_args.kwargs.get("creationflags") == expected_flag

    profile = {"ssh_alias": "fpga-lab", "work_root": "/srv/vivado-builds"}
    handle = rcore.BuildHandle("fpga-lab", "proj", "20261216T010203-abcdef01", "ws1")
    captured: list[str] = []

    def _fake_ssh(_prof, script, **_kw):
        captured.append(script)
        return "STATE=RUNNING\n"

    with patch.object(rcore, "ssh_bash", side_effect=_fake_ssh):
        res = rcore.get_build_status(profile, handle, include_size=False)
    assert res["STATE"] == "RUNNING"
    assert ".fpga-remote-work" in captured[0]
    assert "Remote build directory missing" in captured[0]
    assert "exit 44" in captured[0]


@pytest.mark.asyncio
async def test_schedule_active_remote_polls_caps_concurrency_backoff_and_stale(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import asyncio
    import time

    from vivado_mcp import remote_bridge

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    store = tmp_path / "remote_builds.json"
    now = time.time()
    builds = []
    for idx in range(6):
        h = f"fpga-lab/ws/proj/20261216T01020{idx}-abcdef0{idx}"
        builds.append(
            {
                "handle": h,
                "host": "fpga-lab",
                "workspace": "ws",
                "project": "proj",
                "state": "QUEUED",
                "last_polled_at": 0.0 if idx < 5 else now - 10.0,
                "poll_failures": 0 if idx < 5 else 2,
                "last_error": "",
            }
        )
    store.write_text(json.dumps({"version": 1, "builds": builds}), encoding="utf-8")

    started_handles: list[str] = []

    def _fake_refresh(handle: str, **_kw):
        started_handles.append(handle)
        if handle.endswith("0"):
            raise RuntimeError("Command failed with exit 44: Remote build directory missing")
        raise RuntimeError("Transient SSH timeout")

    remote_bridge._BG_POLL_INFLIGHT.clear()
    with patch.object(remote_bridge, "refresh_remote_build", side_effect=_fake_refresh):
        remote_bridge._schedule_active_remote_polls(
            builds, store_path=store, min_interval_sec=5.0
        )
        # Only 3 tasks should be scheduled concurrently; idx=5 is in exponential backoff (20s).
        assert len(remote_bridge._BG_POLL_INFLIGHT) == 3
        await asyncio.sleep(0.05)

    assert len(started_handles) == 3
    assert all(not h.endswith("5") for h in started_handles)
    saved = json.loads(store.read_text(encoding="utf-8"))["builds"]
    by_handle = {r["handle"]: r for r in saved}
    rec0 = by_handle[builds[0]["handle"]]
    rec1 = by_handle[builds[1]["handle"]]
    assert rec0["state"] == "STALE"
    assert "已停止轮询" in rec0["last_error"]
    assert rec1["state"] == "QUEUED"
    assert rec1["poll_failures"] == 1


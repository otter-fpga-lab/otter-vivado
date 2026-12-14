"""通用单测：control_sets/high_fanout 解析、变体构建、.mmi、OOC 护栏与 manifest.sha256。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from vivado_mcp.analysis.control_sets_parser import (
    format_control_sets_report,
    format_high_fanout_report,
    is_control_sets_text,
    is_high_fanout_text,
    parse_control_sets,
    parse_high_fanout_nets,
)
from vivado_mcp.project_scaffold import promote_artifacts
from vivado_mcp.remote_build import core as rcore
from vivado_mcp.tools.report_tools import get_utilization_report
from vivado_mcp.xpr_build_flow import (
    build_xpr_build_tcl,
    normalize_build_kv_overrides,
    validate_artifact_suffix,
)

_SAMPLE_CS_7SERIES = """
| Tool Version : Vivado v.2024.2 (win64)
| Design       : DEMO_TOP
| Device       : xc7k325ti

Control Set Information

1. Summary
----------
+----------------------------------------------------------+-------+
|                          Status                          | Count |
+----------------------------------------------------------+-------+
| Total control sets                                       |   100 |
|    Minimum number of control sets                        |    92 |
|    Addition due to synthesis replication                 |     5 |
|    Addition due to physical synthesis replication        |     3 |
| Unused register locations in slices containing registers |   420 |
+----------------------------------------------------------+-------+

2. Histogram
------------
+--------------------+-------+
|       Fanout       | Count |
+--------------------+-------+
| Total control sets |   100 |
| >= 0 to < 4        |    15 |
| >= 4 to < 6        |    20 |
| >= 6 to < 8        |    10 |
| >= 8 to < 16       |    25 |
| >= 16              |    30 |
+--------------------+-------+

3. Flip-Flop Distribution
-------------------------
+--------------+-----------------------+------------------------+-----------------+--------------+
| Clock Enable | Synchronous Set/Reset | Asynchronous Set/Reset | Total Registers | Total Slices |
+--------------+-----------------------+------------------------+-----------------+--------------+
| No           | No                    | No                     |            1000 |          250 |
| Yes          | Yes                   | No                     |             800 |          220 |
| No           | No                    | Yes                    |             200 |           70 |
+--------------+-----------------------+------------------------+-----------------+--------------+

4. Detailed Control Set Information
-----------------------------------
+---------+------------+---------------+------------+----------+--------+
| Clock   | Enable     | Set/Reset     | Slice Load | Bel Load | B/Slc  |
+---------+------------+---------------+------------+----------+--------+
| clk_sys | u_isp/ce_a | u_isp/rst_a   |          1 |        2 |   2.00 |
| clk_sys | u_isp/ce_b | u_isp/rst_b   |          1 |        6 |   6.00 |
| clk_sys |            | u_soc/aresetn |          2 |        3 |   1.50 |
| clk_sys | u_dma/en   |               |         10 |       64 |   6.40 |
+---------+------------+---------------+------------+----------+--------+
"""

_SAMPLE_HF = """
| Tool Version : Vivado v.2024.2 (lin64)
| Design       : DEMO_TOP
| Device       : xczu7ev

High Fanout Nets
+-----------------------------+--------+-------------+
| Net Name                    | Fanout | Driver Type |
+-----------------------------+--------+-------------+
| u_rst/sync_rst_n            |   4820 | FDRE        |
| u_ctrl/cfg_valid            |   1250 | LUT4        |
+-----------------------------+--------+-------------+
"""


def test_control_sets_and_high_fanout_parsers_and_offline_tool(tmp_path: Path):
    assert is_control_sets_text(_SAMPLE_CS_7SERIES) is True
    assert is_high_fanout_text(_SAMPLE_HF) is True

    cs = parse_control_sets(_SAMPLE_CS_7SERIES)
    assert cs["design"] == "DEMO_TOP"
    assert cs["total_control_sets"] == 100
    assert cs["summary"]["min_control_sets"] == 92
    assert cs["summary"]["unused_register_locations"] == 420
    assert cs["low_fanout_lt4"] == 15
    assert cs["low_fanout_lt8"] == 45
    assert cs["low_fanout_lt16"] == 70
    assert cs["low_fanout_lt8_pct"] == 45.0
    ff = cs["flip_flop_distribution"]
    assert ff["total_registers"] == 2000
    assert ff["async_reset_ff"] == 200
    assert ff["async_reset_pct"] == 10.0
    assert cs["top_fragmented_modules"][0]["module"] == "u_isp"
    assert cs["top_fragmented_modules"][0]["sets_le8"] == 2

    cs_txt = format_control_sets_report(cs)
    assert "总控制集: 100" in cs_txt and "u_isp" in cs_txt

    hf = parse_high_fanout_nets(_SAMPLE_HF)
    assert hf["count"] == 2
    assert hf["nets"][0]["net"] == "u_rst/sync_rst_n"
    assert hf["nets"][0]["fanout"] == 4820
    assert "4820" in format_high_fanout_report(hf)

    # get_utilization_report(rpt_path=...) auto-dispatches control_sets & high_fanout
    cs_file = tmp_path / "control_sets.rpt"
    cs_file.write_text(_SAMPLE_CS_7SERIES, encoding="utf-8")
    hf_file = tmp_path / "high_fanout_nets.rpt"
    hf_file.write_text(_SAMPLE_HF, encoding="utf-8")
    out_cs = asyncio.run(get_utilization_report(rpt_path=str(cs_file)))
    out_hf = asyncio.run(get_utilization_report(rpt_path=str(hf_file)))
    assert "控制集分析" in out_cs and "u_isp" in out_cs
    assert "高扇出网表" in out_hf and "u_rst/sync_rst_n" in out_hf


def test_xpr_build_variant_overrides_mmi_and_validation(tmp_path: Path):
    xpr = tmp_path / "demo.xpr"
    xpr.write_text("<Project/>\n", encoding="utf-8")

    tcl = build_xpr_build_tcl(
        xpr,
        start="auto",
        to_step="write_bitstream",
        generics={"ENABLE_OPT": 1, "WIDTH": 16},
        verilog_defines={"LITE_MODE": True, "REV": "2"},
        artifact_suffix="lite_v2",
        incr_cache_dir=tmp_path / "cache",
    )
    assert "set_property generic" in tcl
    assert "{ENABLE_OPT=1}" in tcl
    assert "{WIDTH=16}" in tcl
    assert "set_property verilog_define" in tcl
    assert "{LITE_MODE}" in tcl
    assert "{REV=2}" in tcl
    # Restores original project properties before closing
    assert "set_property generic $otter_orig_generic" in tcl
    assert "write_mem_info -force $mmi" in tcl
    assert "${top}_lite_v2.$ext" in tcl

    with pytest.raises(ValueError):
        normalize_build_kv_overrides({"BAD;KEY": "1"})
    with pytest.raises(ValueError):
        normalize_build_kv_overrides({"OK": "1; exec rm -rf"})
    with pytest.raises(ValueError):
        validate_artifact_suffix("../escape")


def test_remote_tcl_assets_and_medium_ooc_guard_and_ip_cache(tmp_path: Path):
    tcl_asset = (
        Path(rcore.ASSET_ROOT) / "vivado_project_build.tcl"
    ).read_text(encoding="utf-8")
    assert "existing_wrappers" in tcl_asset
    assert "set_property top $expected_top" in tcl_asset
    assert "write_mem_info -force" in tcl_asset
    assert "report_control_sets -verbose" in tcl_asset
    assert "report_high_fanout_nets" in tcl_asset
    assert "FPGA_REMOTE_GENERICS" in tcl_asset
    assert "FPGA_REMOTE_ARTIFACT_SUFFIX" in tcl_asset

    # Medium-tier part on 30.5 GiB host with 8 GiB swap caps max_jobs=16 -> 4 (cold OOC guard)
    prof = {"max_jobs": 16}
    probe_32g_low_swap = {
        "MEM_KIB": str(int(30.5 * 1024 * 1024)),
        "MEM_AVAILABLE_KIB": str(28 * 1024 * 1024),
        "SWAP_TOTAL_KIB": str(8 * 1024 * 1024),
        "SWAP_FREE_KIB": str(8 * 1024 * 1024),
    }
    g1 = rcore.evaluate_remote_memory_guard(
        probe_32g_low_swap, prof, part="xc7k325tifbg676-2L", requested_jobs=None
    )
    assert g1["tier"] == "medium" and g1["effective_jobs"] == 4

    probe_32g_big_swap = dict(probe_32g_low_swap, SWAP_TOTAL_KIB=str(32 * 1024 * 1024))
    g2 = rcore.evaluate_remote_memory_guard(
        probe_32g_big_swap, prof, part="xc7k325tifbg676-2L", requested_jobs=None
    )
    assert g2["effective_jobs"] == 6

    # launch_remote_build exposes FPGA_REMOTE_IP_CACHE even for native run-tcl jobs
    tcl_info = rcore.TclJobInfo(
        root=tmp_path,
        manifest=tmp_path / "job.json",
        name="sweep",
        vivado_version="2024.2",
        entry="run.tcl",
        arguments=(),
        files=(),
        required_outputs=(),
        reports={},
        source_identity={},
        part="xc7k325t",
    )
    handle = rcore.BuildHandle("fpga-lab", "sweep", "20261214T160000-abcdef12", "ws1")
    host_prof = {
        "ssh_alias": "fpga-lab",
        "work_root": "/home/wwy/fpga-build",
        "scheduler": "nohup",
        "max_jobs": 8,
        "max_parallel_builds": 1,
        "warn_free_gib": 30,
        "min_free_gib": 10,
        "tools": {"vivado": {"2024.2": "/tools/Xilinx/Vivado/2024.2"}, "petalinux": {}},
    }
    captured: list[str] = []
    with patch.object(rcore, "ssh_bash", side_effect=lambda p, s, **kw: captured.append(s) or "OK"):
        rcore.launch_remote_build(
            host_prof,
            tcl_info,
            handle,
            4,
            "/tools/Xilinx/Vivado/2024.2",
            options=rcore.BuildOptions(
                target="script",
                generics=("MODE=3",),
                verilog_defines=("USE_FAST=1",),
                artifact_suffix="m3",
            ),
        )
    assert captured
    assert "FPGA_REMOTE_IP_CACHE=/home/wwy/fpga-build/cache/ip/2024.2/xc7k325t" in captured[0]
    assert "FPGA_REMOTE_GENERICS=MODE=3" in captured[0]
    assert "FPGA_REMOTE_ARTIFACT_SUFFIX=m3" in captured[0]


def test_promote_artifacts_updates_sha256_manifest_preserving_other_entries(tmp_path: Path):
    proj = tmp_path / "PRJ_DEMO"
    impl = proj / "PRJ_DEMO.runs" / "impl_1"
    dl = proj / "Download"
    impl.mkdir(parents=True)
    dl.mkdir(parents=True)
    (proj / "PRJ_DEMO.xpr").write_text("<Project/>\n", encoding="utf-8")
    (impl / "TOP.bit").write_bytes(b"BIT-NEW")
    (impl / "TOP.mmi").write_text("<MemInfo/>\n", encoding="utf-8")

    # Pre-existing manifest with an unrelated artifact entry
    keep_sha = "a" * 64
    (dl / "manifest.sha256").write_text(f"{keep_sha}  OTHER_VARIANT.bit\n", encoding="utf-8")

    res = promote_artifacts(proj, note="release check")
    assert res["sha256_manifest"] == str(dl / "manifest.sha256")
    manifest_text = (dl / "manifest.sha256").read_text(encoding="utf-8")
    assert f"{keep_sha}  OTHER_VARIANT.bit" in manifest_text
    assert "  TOP.bit" in manifest_text
    assert "  TOP.mmi" in manifest_text

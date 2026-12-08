"""按模块层级资源占用、外部活跃 Vivado 识别与历史流水线状态修正回归测试。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from vivado_mcp.analysis.util_parser import (
    format_hierarchical_utilization,
    is_hierarchical_utilization_text,
    parse_hierarchical_utilization,
)
from vivado_mcp.batch_jobs import build_ooc_synth_tcl, parse_directory_reports
from vivado_mcp.build_pipeline import compute_build_pipeline
from vivado_mcp.system_telemetry import _extract_vivado_cmd_meta, scan_eda_processes
from vivado_mcp.tools.console_app_tools import (
    _extract_hier_from_dcp,
    _read_guarded_hier_utilization,
    _synthesize_external_vivado_jobs,
)
from vivado_mcp.tools.report_tools import get_utilization_report
from vivado_mcp.vivado.tcl_utils import TclResult

_HIER_7SERIES_SAMPLE = (
    "| Design       : demo_top\n"
    "| Device       : xc7k325tffg676-2\n"
    "| Design State : Routed\n\n"
    "1. Utilization by Hierarchy\n"
    "---------------------------\n\n"
    "| Instance | Module | Total LUTs | Logic LUTs | LUTRAMs | SRLs | FFs "
    "| RAMB36 | RAMB18 | DSP Blocks |\n"
    "| demo_top | (top) | 10000 | 9000 | 800 | 200 | 12000 | 20 | 4 | 30 |\n"
    "|   (demo_top) | (top) | 100 | 100 | 0 | 0 | 50 | 0 | 0 | 0 |\n"
    "|   u_isp | isp_core | 7500 | 6800 | 600 | 100 | 8000 | 16 | 2 | 24 |\n"
    "|     (u_isp) | isp_core | 500 | 500 | 0 | 0 | 300 | 0 | 0 | 0 |\n"
    "|     u_filter | bilateral_f | 7000 | 6300 | 600 | 100 | 7700 | 16 | 2 | 24 |\n"
    "|   u_dma | dma_ctrl | 2400 | 2100 | 200 | 100 | 3950 | 4 | 2 | 6 |\n"
)

_HIER_USPLUS_SAMPLE = (
    "| Design       : us_top\n"
    "| Device       : xczu7ev-ffvc1156-2-i\n"
    "| Design State : Synthesized\n\n"
    "1. Utilization by Hierarchy\n"
    "---------------------------\n\n"
    "| Instance | Module | Total LUTs | Logic LUTs | LUTRAMs | SRLs | FFs "
    "| RAMB36 | RAMB18 | URAM | DSP48 Blocks |\n"
    "| us_top | (top) | 4000 | 3800 | 200 | 0 | 5000 | 10 | 2 | 4 | 12 |\n"
    "|   u_buf | line_buf | 1200 | 1000 | 200 | 0 | 1500 | 10 | 2 | 4 | 0 |\n"
)


class TestHierarchicalUtilization:
    def test_parse_7series_and_usplus_with_uram_and_format(self):
        assert is_hierarchical_utilization_text(_HIER_7SERIES_SAMPLE) is True
        assert is_hierarchical_utilization_text("plain text") is False

        rep = parse_hierarchical_utilization(_HIER_7SERIES_SAMPLE)
        assert rep.parse_error == ""
        assert rep.design == "demo_top"
        assert rep.device == "xc7k325tffg676-2"
        assert rep.design_state == "Routed"
        assert rep.has_uram is False
        assert len(rep.rows) == 6
        assert rep.rows[0].depth == 0 and rep.rows[0].path == "demo_top"
        assert rep.rows[1].is_self is True and rep.rows[1].path == "demo_top/(self)"
        assert rep.rows[2].depth == 1 and rep.rows[2].path == "demo_top/u_isp"
        assert rep.rows[4].depth == 2 and rep.rows[4].path == "demo_top/u_isp/u_filter"
        assert rep.rows[0].bram_tiles == 22.0

        d = rep.to_dict()
        assert d["totals"]["lut"] == 10000
        assert d["rows"][2]["lut_pct"] == 75.0

        txt = format_hierarchical_utilization(rep, max_depth=2, sort_by="lut")
        assert "demo_top" in txt and "u_filter" in txt and "75.0%" in txt

        rep_us = parse_hierarchical_utilization(_HIER_USPLUS_SAMPLE)
        assert rep_us.has_uram is True
        assert rep_us.rows[0].uram == 4
        assert rep_us.rows[0].dsp == 12
        txt_us = format_hierarchical_utilization(rep_us, max_depth=2)
        assert "URAM" in txt_us

    @pytest.mark.asyncio
    async def test_get_utilization_report_live_hier_and_offline_rpt(self, tmp_path: Path):
        rpt = tmp_path / "u.rpt"
        rpt.write_text(_HIER_7SERIES_SAMPLE, encoding="utf-8")

        # Offline parse requires no Vivado session
        out_off = await get_utilization_report(rpt_path=str(rpt), depth=2)
        assert "Utilization by Hierarchy" in out_off
        assert "u_filter" in out_off

        # Live session hierarchical mode
        session = AsyncMock()
        session.execute = AsyncMock(
            return_value=TclResult(output=_HIER_7SERIES_SAMPLE, return_code=0, is_error=False)
        )
        with patch("vivado_mcp.tools.report_tools._require_session", return_value=session):
            out_live = await get_utilization_report(hierarchical=True, depth=4)
        assert "u_isp" in out_live
        call_cmd = session.execute.call_args.args[0]
        assert "report_utilization -hierarchical -hierarchical_depth 4 -return_string" in call_cmd

    def test_ooc_tcl_emits_hier_and_directory_scanner_discovers_it(self, tmp_path: Path):
        rtl = tmp_path / "top.sv"
        rtl.write_text("module top; endmodule\n", encoding="utf-8")
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        tcl, _, _ = build_ooc_synth_tcl(
            top="top",
            part="xc7k325tffg676-2",
            files=[str(rtl)],
            output_dir=out_dir,
            job_dir=out_dir,
        )
        assert "report_utilization -hierarchical -hierarchical_depth 4 -file " in tcl
        assert "utilization_hier.rpt" in tcl

        hier_f = out_dir / "utilization_hier.rpt"
        hier_f.write_text(_HIER_7SERIES_SAMPLE, encoding="utf-8")
        parsed = parse_directory_reports(out_dir)
        assert parsed["hier_utilization_report"] == str(hier_f.resolve())


class TestExternalVivadoAndPipelineFix:
    def test_extract_cmd_meta_and_classify_external_active_not_orphan(self, tmp_path: Path):
        log_file = tmp_path / "vivado_ooc.log"
        log_file.write_text("Phase 2.4 Global Place Phase1\n", encoding="utf-8")
        tcl_file = tmp_path / "run_ooc.tcl"
        tcl_file.write_text(
            "synth_design -top my_isp_top -part xc7k325tffg676-2 -mode out_of_context\n",
            encoding="utf-8",
        )
        cmd = (
            f'"C:/Xilinx/Vivado/2024.2/bin/unwrapped/win64.o/vivado.exe" '
            f"-mode batch -nojournal -log {log_file} -source {tcl_file}"
        )
        meta = _extract_vivado_cmd_meta(cmd)
        assert meta["mode"] == "batch"
        assert meta["vivado_version"] == "2024.2"
        assert meta["log_path"] == str(log_file)
        assert meta["source_path"] == str(tcl_file)

        raw_procs = [
            {
                "pid": 48096,
                "parent_pid": 58720,
                "name": "vivado.exe",
                "rss_mb": 4200.0,
                "uptime_sec": 320.0,
                "command_hint": cmd,
                "killable": True,
                "inferred_client": "",
                "inferred_client_pid": None,
                "project_hint": "run_ooc.tcl",
                **meta,
            },
            {
                "pid": 17676,
                "parent_pid": 999,
                "name": "hw_server.exe",
                "rss_mb": 28.0,
                "uptime_sec": 900.0,
                "command_hint": "hw_server.exe -s tcp:127.0.0.1:3121",
                "killable": True,
                "inferred_client": "",
                "inferred_client_pid": None,
                "project_hint": "",
            },
        ]
        with patch(
            "vivado_mcp.system_telemetry._raw_eda_process_list",
            return_value=({}, raw_procs),
        ):
            scanned = scan_eda_processes({})

        by_pid = {p["pid"]: p for p in scanned}
        assert by_pid[48096]["external_active"] is True
        assert by_pid[48096]["is_orphan"] is False
        assert by_pid[17676]["is_orphan"] is True

        # Synthesize into live batch_jobs
        jobs, roots = _synthesize_external_vivado_jobs({"eda_processes": scanned}, [])
        assert len(jobs) == 1
        j = jobs[0]
        assert j["job_id"] == "ext_pid_48096"
        assert j["external"] is True
        assert j["status"] == "running"
        assert j["kind"] == "ooc_synth"
        assert j["top"] == "my_isp_top"
        assert j["part"] == "xc7k325tffg676-2"
        assert "Phase 2.4 Global Place Phase1" in j["current_phase"]
        assert tmp_path in roots

    def test_historical_full_build_not_misclassified_when_runs_overwritten(self, tmp_path: Path):
        proj = tmp_path / "PRJ_DEMO"
        runs = proj / "PRJ_DEMO.runs"
        for sub in ("synth_1", "impl_1"):
            d = runs / sub
            d.mkdir(parents=True)
            (d / ".vivado.end.rst").write_text("", encoding="utf-8")
            (d / "runme.log").write_text("synth_design completed\n", encoding="utf-8")
            # Simulate a later build overwriting .runs/ hours AFTER the historical job finished
            future = time.time() + 3600
            os.utime(d / ".vivado.end.rst", (future, future))
            os.utime(d / "runme.log", (future, future))

        hist_job = {
            "job_id": "20261208_001258_tcl_b357d2",
            "kind": "batch_tcl",
            "status": "completed",
            "started_at": time.time() - 7200,
            "finished_at": time.time() - 6800,
            "runs_dir": str(runs),
            "current_phase": "Finished Running Vector less Activity Propagation",
            "timing": {"parse_status": "ok", "wns": 0.905, "stage": "post-route"},
            "utilization": {"lut": {"used": 100, "avail": 1000, "pct": 10.0}},
            "reports": [{"name": "TOP.bit", "path": str(runs / "impl_1" / "TOP.bit")}],
        }
        pipe = compute_build_pipeline(hist_job, source="batch_job")
        assert pipe is not None
        assert "工程与 BD 脚本" not in pipe["headline"]
        assert "布局布线" in pipe["headline"]
        by_id = {s["id"]: s["state"] for s in pipe["stages"]}
        assert by_id["synth"] == "done"
        assert by_id["impl"] == "done"
        assert by_id["bitstream"] == "done"


class TestConsoleHierActions:
    def test_read_and_extract_hier_utilization_guarded(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        proj_dir = tmp_path / "proj"
        impl_dir = proj_dir / "proj.runs" / "impl_1"
        impl_dir.mkdir(parents=True)
        rpt = impl_dir / "utilization_hier.rpt"
        rpt.write_text(_HIER_7SERIES_SAMPLE, encoding="utf-8")
        dcp = impl_dir / "top_routed.dcp"
        dcp.write_bytes(b"FAKE-DCP")

        app_ctx = MagicMock()
        app_ctx.run_monitors.snapshots.return_value = []
        app_ctx.batch_jobs.allowed_report_roots.return_value = [proj_dir / "proj.runs"]
        app_ctx.shared_registry = None

        # 1. read_hier_utilization succeeds for allowlisted report
        res = _read_guarded_hier_utilization(app_ctx, str(rpt))
        assert res["hier"]["totals"]["lut"] == 10000
        assert len(res["hier"]["rows"]) == 6

        # Outside root rejected
        outside = tmp_path / "outside.rpt"
        outside.write_text(_HIER_7SERIES_SAMPLE, encoding="utf-8")
        with pytest.raises(ValueError, match="访问被拒绝"):
            _read_guarded_hier_utilization(app_ctx, str(outside))

        # 2. extract_hier_utilization writes to cache and hits cache on 2nd call
        run_calls = []

        def _fake_run(cmd, **kwargs):
            run_calls.append(cmd)
            tcl_path = Path(cmd[cmd.index("-source") + 1])
            tcl_text = tcl_path.read_text(encoding="utf-8")
            # Extract cache_rpt path from -file "..."
            m_out = tcl_text.split("-file ", 1)[1].splitlines()[0].strip().strip('"')
            Path(m_out).write_text(_HIER_7SERIES_SAMPLE, encoding="utf-8")
            return MagicMock(returncode=0, stdout="ok", stderr="")

        with (
            patch("vivado_mcp.tools.console_app_tools.find_vivado", return_value="vivado.bat"),
            patch("vivado_mcp.tools.console_app_tools.subprocess.run", side_effect=_fake_run),
        ):
            ext1 = _extract_hier_from_dcp(app_ctx, str(dcp))
            ext2 = _extract_hier_from_dcp(app_ctx, str(dcp))

        assert len(run_calls) == 1  # second call hit cache!
        assert ext1["from_cache"] is False
        assert ext2["from_cache"] is True
        assert ext1["hier"]["totals"]["dsp"] == 30
        assert json.dumps(ext1, ensure_ascii=False)

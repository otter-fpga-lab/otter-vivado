"""VIV-3: 不启动 Vivado 的工程预检（preflight）。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from vivado_mcp import preflight as pf
from vivado_mcp.preflight import (
    blocked_payload,
    preflight_main,
    preflight_target,
    run_preflight,
    shrink,
)


def _file(path: str) -> str:
    return f'      <File Path="{path}"/>\n'


def _make_project(
    root: Path,
    *,
    top: str = "top",
    srcs: dict[str, str] | None = None,
    extra_design: list[str] = (),
    xdc: bool = True,
    xci: str | None = None,
    bd: str | None = None,
    incr: str | None = None,
    name: str = "demo",
) -> Path:
    proj = root / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    rtl = root / "rtl"
    rtl.mkdir(exist_ok=True)
    default_src = "module top(input a, output b);\nassign b = a;\nendmodule\n"
    srcs = {"top.v": default_src} if srcs is None else srcs
    design = ""
    for fname, body in srcs.items():
        (rtl / fname).write_text(body, encoding="utf-8")
        design += _file(f"$PPRDIR/../rtl/{fname}")
    for raw in extra_design:
        design += _file(raw)
    blocks = runs = ""
    if xci:
        ipdir = proj / f"{name}.srcs" / "sources_1" / "ip" / xci
        ipdir.mkdir(parents=True)
        (ipdir / f"{xci}.xci").write_text("{}", encoding="utf-8")
        blocks += (
            f'    <FileSet Name="{xci}" Type="BlockSrcs" RelSrcDir="$PSRCDIR/{xci}">\n'
            + _file(f"$PSRCDIR/sources_1/ip/{xci}/{xci}.xci")
            + "    </FileSet>\n"
        )
        runs += f'    <Run Id="{xci}_synth_1" Type="Ft3:Synth" SrcSet="{xci}" State="current"/>\n'
    if bd:
        bddir = proj / f"{name}.srcs" / "sources_1" / "bd" / bd
        bddir.mkdir(parents=True)
        (bddir / f"{bd}.bd").write_text("{}", encoding="utf-8")
        design += _file(f"$PSRCDIR/sources_1/bd/{bd}/{bd}.bd")
    constrs = ""
    if xdc:
        (rtl / "pins.xdc").write_text("# pins\n", encoding="utf-8")
        constrs = _file("$PPRDIR/../rtl/pins.xdc")
    incr_attr = f' IncrementalCheckpoint="{incr}"' if incr else ""
    xpr = proj / f"{name}.xpr"
    xpr.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<Project Version="7" Minor="61" Path="x">\n'
        '  <Configuration><Option Name="Part" Val="xc7a35tcsg324-1"/></Configuration>\n'
        '  <FileSets Version="1" Minor="31">\n'
        '    <FileSet Name="sources_1" Type="DesignSrcs" RelSrcDir="$PSRCDIR/sources_1">\n'
        f'{design}      <Config><Option Name="TopModule" Val="{top}"/></Config>\n    </FileSet>\n'
        '    <FileSet Name="constrs_1" Type="Constrs" RelSrcDir="$PSRCDIR/constrs_1">\n'
        f"{constrs}    </FileSet>\n"
        f"{blocks}  </FileSets>\n  <Runs Version=\"1\" Minor=\"22\">\n"
        f'    <Run Id="synth_1" Type="Ft3:Synth" SrcSet="sources_1" State="current"{incr_attr}/>\n'
        '    <Run Id="impl_1" Type="Ft2:EntireDesign" SynthRun="synth_1" State="current"/>\n'
        f"{runs}  </Runs>\n</Project>\n",
        encoding="utf-8",
    )
    return xpr


def _codes(items: list[dict]) -> set[str]:
    return {i["code"] for i in items}


def _touch(p: Path, t: float) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text("x", encoding="utf-8")
    os.utime(p, (t, t))


def test_clean_project_ok_and_fast(tmp_path):
    srcs = {f"m{i}.v": f"module m{i}(input a);\nendmodule\n" for i in range(70)}
    srcs["top.v"] = "module top #(parameter W=1) (input a);\nendmodule\n"
    xpr = _make_project(tmp_path, srcs=srcs)
    t0 = time.monotonic()
    res = run_preflight(xpr, lint=False)
    assert time.monotonic() - t0 < 3.0
    assert res["ok"] is True and res["errors"] == [] and res["warnings"] == []
    assert res["top"] == "top" and res["lint"] == "off"
    assert len(json.dumps(res, ensure_ascii=False).encode()) < 2000


def test_missing_files_top_and_bd_wrapper_duplicate(tmp_path):
    xpr = _make_project(
        tmp_path,
        top="nope",
        extra_design=[
            "$PPRDIR/../rtl/gone.v",
            "$PSRCDIR/sources_1/bd/sys/hdl/sys_wrapper.v",
            "$PSRCDIR/sources_1/imports/hdl/sys_wrapper.v",
        ],
        xdc=False,
    )
    for sub in ("bd/sys/hdl", "imports/hdl"):
        _touch(xpr.parent / "demo.srcs" / "sources_1" / sub / "sys_wrapper.v", time.time())
    res = run_preflight(xpr, lint=False)
    assert res["ok"] is False
    assert {"missing_file", "top_not_found", "duplicate_source"} <= _codes(res["errors"])
    assert any("gone.v" in e["msg"] for e in res["errors"])


def test_top_from_bd_wrapper_vhdl_and_attributed_module(tmp_path):
    xpr = _make_project(tmp_path, top="sys_wrapper", srcs={}, bd="sys")
    assert "top_not_found" not in _codes(run_preflight(xpr, lint=False)["errors"])
    xpr2 = _make_project(
        tmp_path / "b", top="core", srcs={"core.vhd": "entity core is\nend entity;\n"}
    )
    assert run_preflight(xpr2, lint=False)["ok"] is True
    xpr3 = _make_project(
        tmp_path / "c",
        top="top",
        srcs={"top.v": '(* keep_hierarchy = "yes" *) module top(input a);\nendmodule\n'},
    )
    assert run_preflight(xpr3, lint=False)["ok"] is True


def test_ooc_ip_stale_lists_run_with_history_and_blocks_impl(tmp_path):
    xpr = _make_project(tmp_path, xci="fifo_0")
    proj = xpr.parent
    now = time.time()
    rdir = proj / "demo.runs" / "fifo_0_synth_1"
    _touch(rdir / ".vivado.begin.rst", now - 500)
    _touch(rdir / ".vivado.end.rst", now - 380)
    _touch(rdir / "fifo_0.dcp", now - 380)
    _touch(proj / "demo.srcs" / "sources_1" / "ip" / "fifo_0" / "fifo_0.xci", now - 10)
    res = run_preflight(xpr, lint=False)
    assert res["ok"] is True
    assert res["ooc_resynth"] == [{"run": "fifo_0_synth_1", "last_s": 120}]
    assert res["ooc_est_serial_s"] == 120
    blocked = run_preflight(xpr, start="impl", lint=False)
    assert "ooc_stale" in _codes(blocked["errors"])
    # 新 DCP（.gen 布局）→ 不再过期
    _touch(proj / "demo.gen" / "sources_1" / "ip" / "fifo_0" / "fifo_0.dcp", now)
    assert "ooc_resynth" not in run_preflight(xpr, lint=False)


def test_bd_newer_than_generated_outputs_and_ooc_dcp(tmp_path):
    xpr = _make_project(tmp_path, top="sys_wrapper", srcs={}, bd="sys", xci="sys_clk_0")
    proj = xpr.parent
    now = time.time()
    rdir = proj / "demo.runs" / "sys_clk_0_synth_1"
    _touch(rdir / "sys_clk_0.dcp", now - 50)
    (rdir / "runme.log").write_text(
        "synth_design: Time (s): cpu = 00:00:40 ; elapsed = 00:01:05\n", encoding="utf-8"
    )
    _touch(proj / "demo.srcs" / "sources_1" / "ip" / "sys_clk_0" / "sys_clk_0.xci", now - 100)
    _touch(proj / "demo.gen" / "sources_1" / "bd" / "sys" / "synth" / "sys.v", now - 100)
    _touch(proj / "demo.srcs" / "sources_1" / "bd" / "sys" / "sys.bd", now)
    res = run_preflight(xpr, lint=False)
    assert res["ok"] is True and "bd_stale" in _codes(res["warnings"])
    assert res["ooc_resynth"] == [{"run": "sys_clk_0_synth_1", "why": "bd_newer", "last_s": 65}]
    assert res["ooc_est_serial_s"] == 65
    blocked = run_preflight(xpr, start="impl", lint=False)
    assert {"bd_stale", "ooc_stale"} <= _codes(blocked["errors"])


def test_incremental_dcp_missing_and_non_ascii(tmp_path):
    xpr = _make_project(tmp_path, incr="$PSRCDIR/utils_1/imports/synth_1/top.dcp")
    res = run_preflight(xpr, lint=False)
    assert res["ok"] is True and "incr_dcp_missing" in _codes(res["warnings"])
    xpr2 = _make_project(tmp_path / "工程")
    assert "non_ascii_path" in _codes(run_preflight(xpr2, lint=False)["errors"])


def test_lint_errors_block_and_skip_gracefully(tmp_path, monkeypatch):
    xpr = _make_project(tmp_path)
    monkeypatch.setattr(
        pf,
        "_run_lint",
        lambda files: (f"ran:{len(files)}", [
            {"file": str(files[0]), "line": 3, "rule": "preprocessor-unbalanced", "message": "x"}
        ]),
    )
    res = run_preflight(xpr)
    assert res["lint"] == "ran:1" and "rtl_lint" in _codes(res["errors"])
    monkeypatch.undo()
    monkeypatch.setattr(pf, "_rtl_coding_cli", lambda: None)
    res2 = run_preflight(xpr)
    assert res2["ok"] is True and res2["lint"] == "skipped:no_otter_rtl_coding"


@pytest.mark.skipif(
    pf._rtl_coding_cli() is None or shutil.which("node") is None,
    reason="otter-rtl-coding / node 不可用",
)
def test_real_eda_compat_detects_ifdef_and_duplicate_decl(tmp_path):
    xpr = _make_project(
        tmp_path,
        srcs={
            "top.v": "module top(input a);\n`ifdef FOO\nwire w;\nendmodule\n",
            "sub.v": "module sub(input a);\nwire w_dup;\nwire w_dup;\nendmodule\n",
        },
    )
    res = run_preflight(xpr)
    assert res["lint"].startswith("ran:")
    msgs = " ".join(e["msg"] for e in res["errors"] if e["code"] == "rtl_lint")
    assert "preprocessor-unbalanced" in msgs and "duplicate-declaration" in msgs


def test_shrink_and_blocked_payload_under_budget():
    res = {
        "ok": False,
        "errors": [{"code": "missing_file", "msg": "x" * 300} for _ in range(60)],
        "warnings": [{"code": "w", "msg": "y" * 100} for _ in range(30)],
    }
    out = shrink(dict(res))
    assert len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode()) <= 2000
    assert out["omitted"] > 0 and out["errors"]
    blk = blocked_payload(out)
    assert len(json.dumps(blk, ensure_ascii=False, separators=(",", ":")).encode()) <= 2048


def test_preflight_target_detection(tmp_path):
    xpr = _make_project(tmp_path)
    x = str(xpr).replace("\\", "/")
    assert preflight_target(xpr_build={"xpr": x, "from": "impl"}) == (x, "impl")
    got = preflight_target(tcl_content=f"open_project {{{x}}}\nlaunch_runs impl_1\n")
    assert got and Path(got[0]) == xpr and got[1] is None
    assert preflight_target(tcl_content=f"open_project {{{x}}}\nreport_utilization\n") is None
    create = f"create_project p {tmp_path}/n\nlaunch_runs synth_1\n"
    assert preflight_target(tcl_content=create) is None


def test_run_batch_tcl_blocks_overrides_and_attaches_warnings(tmp_path, monkeypatch):
    from vivado_mcp.tools import batch_tools

    xpr = _make_project(tmp_path, top="nope")

    async def _boom(*a, **k):
        raise AssertionError("must not evaluate admission / launch")

    monkeypatch.setattr(batch_tools, "_evaluate_start_admission", _boom)
    out = json.loads(asyncio.run(batch_tools.run_batch_tcl(xpr_build={"xpr": str(xpr)})))
    assert out["status"] == "preflight_blocked"
    assert "top_not_found" in _codes(out["preflight"]["errors"])
    assert "skip_preflight" in out["hint"]

    # skip_preflight=True 放行进入 admission（这里用 fake admission 校验）
    called = []

    async def _admit(*a, **k):
        called.append(True)
        return {"can_start": True}

    class _FakeJob:
        job_id = "j_pf"
        status = "running"

        def to_dict(self):
            return {"job_id": "j_pf", "status": "running", "kind": "batch_tcl"}

    class _FakeReg:
        async def start_batch_tcl(self, **kw):
            return _FakeJob()

    monkeypatch.setattr(batch_tools, "_evaluate_start_admission", _admit)
    monkeypatch.setattr(batch_tools, "_registry", lambda ctx: _FakeReg())
    monkeypatch.setattr(batch_tools, "_console_url", lambda ctx, jid: "")
    monkeypatch.setattr(batch_tools, "_collect_memory_warning", lambda: asyncio.sleep(0))

    res_skip = json.loads(
        asyncio.run(
            batch_tools.run_batch_tcl(
                xpr_build={"xpr": str(xpr)}, skip_preflight=True, wait=False
            )
        )
    )
    assert called and res_skip["job_id"] == "j_pf"

    # 有 warnings（无 errors）时正常放行并附带 preflight.warnings
    xpr_w = _make_project(tmp_path / "w", incr="$PSRCDIR/utils_1/imports/synth_1/missing.dcp")
    res_w = json.loads(
        asyncio.run(batch_tools.run_batch_tcl(xpr_build={"xpr": str(xpr_w)}, wait=False))
    )
    assert res_w["job_id"] == "j_pf"
    assert any("incr_dcp_missing" in w for w in res_w["preflight"]["warnings"])


def test_cli_preflight_and_run_batch_block_override_warnings(tmp_path, monkeypatch, capsys):
    xpr = _make_project(tmp_path, top="nope")
    assert preflight_main(["--xpr", str(xpr), "--no-lint"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    good = _make_project(tmp_path / "g")
    assert preflight_main([str(good), "--no-lint"]) == 0
    capsys.readouterr()

    from vivado_mcp import run_batch_cli

    def _no_registry(*a, **k):
        raise AssertionError("must not launch")

    monkeypatch.setattr(run_batch_cli, "BatchJobRegistry", _no_registry)
    rc = run_batch_cli.run_batch_main(["--flow", "xpr_build", "--xpr", str(xpr)])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "preflight_blocked" and "--no-preflight" in out["hint"]

    class _FakeJob:
        job_id = "cli_pf"
        status = "running"
        pid = 1234
        log_path = "a.log"
        output_dir = "out"

    class _FakeReg:
        def __init__(self, jobs_dir=None):
            pass

        async def start_batch_tcl(self, **kw):
            return _FakeJob()

    monkeypatch.setattr(run_batch_cli, "BatchJobRegistry", _FakeReg)
    rc2 = run_batch_cli.run_batch_main(
        ["--flow", "xpr_build", "--xpr", str(xpr), "--no-preflight", "--detach"]
    )
    assert rc2 == 0 and json.loads(capsys.readouterr().out)["job_id"] == "cli_pf"

    xpr_w = _make_project(tmp_path / "cw", incr="$PSRCDIR/utils_1/imports/synth_1/m.dcp")
    rc3 = run_batch_cli.run_batch_main(
        ["--flow", "xpr_build", "--xpr", str(xpr_w), "--detach", "--quiet"]
    )
    assert rc3 == 0
    out3 = json.loads(capsys.readouterr().out)
    assert any("incr_dcp_missing" in w for w in out3["preflight"]["warnings"])


def test_preflight_xpr_mcp_tool(tmp_path):
    from vivado_mcp.tools.introspect_tools import preflight_xpr

    xpr = _make_project(tmp_path)
    out = json.loads(asyncio.run(preflight_xpr(str(xpr))))
    assert out["ok"] is True and out["top"] == "top" and "errors" in out


def test_preflight_detects_bd_version_mismatch_and_locked_xci(tmp_path):
    proj_dir = tmp_path / "PRJ_LOCK"
    bd_dir = proj_dir / "PRJ_LOCK.srcs" / "sources_1" / "bd" / "soc"
    ip_dir = bd_dir / "ip" / "soc_axi_intc_0"
    src_dir = proj_dir / "PRJ_LOCK.srcs" / "sources_1" / "new"
    ip_dir.mkdir(parents=True)
    src_dir.mkdir(parents=True)
    (src_dir / "top.sv").write_text("module top; endmodule\n", encoding="utf-8")
    (bd_dir / "soc.bd").write_text(
        json.dumps({"design": {"design_info": {"name": "soc", "tool_version": "2022.1"}}}),
        encoding="utf-8",
    )
    (ip_dir / "soc_axi_intc_0.xci").write_text(
        json.dumps(
            {
                "ip_inst": {
                    "xci_name": "soc_axi_intc_0",
                    "parameters": {
                        "runtime_parameters": {
                            "MANAGED": [{"value": "FALSE"}],
                            "SWVERSION": [{"value": "2022.1"}],
                        },
                        "project_parameters": {
                            "DEVICE": [{"value": "xc7k325t"}],
                            "PACKAGE": [{"value": "fbg676"}],
                            "SPEEDGRADE": [{"value": "-2"}],
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    xpr = proj_dir / "PRJ_LOCK.xpr"
    xpr.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!-- Product Version: Vivado v2024.2 (64-bit) -->\n'
        f'<Project Version="7" Minor="68" Path="{xpr}">\n'
        '  <Configuration><Option Name="Part" Val="xc7k325tifbg676-2L"/></Configuration>\n'
        '  <FileSets>\n'
        '    <FileSet Name="sources_1" Type="DesignSrcs">\n'
        '      <File Path="$PSRCDIR/sources_1/new/top.sv"/>\n'
        '      <File Path="$PSRCDIR/sources_1/bd/soc/soc.bd"/>\n'
        '      <Config><Option Name="TopModule" Val="top"/></Config>\n'
        '    </FileSet>\n'
        '  </FileSets>\n'
        '  <Runs><Run Id="synth_1" Type="Ft3:Synth" SrcSet="sources_1"/></Runs>\n'
        '</Project>\n',
        encoding="utf-8",
    )

    res = run_preflight(xpr, lint=False)
    assert res["ok"] is True
    codes = {w["code"] for w in res["warnings"]}
    assert "bd_version_mismatch" in codes
    assert "ip_locked_risk" in codes
    msg = next(w["msg"] for w in res["warnings"] if w["code"] == "ip_locked_risk")
    assert "soc_axi_intc_0" in msg
    assert "MANAGED=FALSE" in msg
    assert "SWVERSION=2022.1!=2024.2" in msg
    assert "part=" in msg


"""Batch 2 UX-01 ~ UX-09 专项回归测试（全本地隔离，不触碰真实业务工程）。"""

from __future__ import annotations

import os
import struct
from pathlib import Path

import pytest

from vivado_mcp.analysis.bit_header_parser import format_bit, parse_bit
from vivado_mcp.analysis.xpr_parser import format_xpr, parse_xpr
from vivado_mcp.batch_jobs import (
    BatchJob,
    BatchJobRegistry,
    parse_directory_reports,
    summarize_build_target,
)
from vivado_mcp.system_telemetry import (
    format_memory_guard_warning,
    recommended_vivado_jobs,
)
from vivado_mcp.toolchain_profiles import (
    allocate_ascii_sandbox,
    build_chained_hook_tcl,
    build_safe_strategy_and_hook_tcl,
    filter_vendor_log_noise,
    is_fmsh_noise_line,
    list_toolchain_profiles,
    merge_profile_env,
    pick_preferred_run_log,
    resolve_toolchain_profile,
    strip_utf8_bom_to_copy,
    sync_sandbox_outputs,
)
from vivado_mcp.watch_engine import (
    LogWatchState,
    extract_runs_dirs_from_tcl,
    scan_child_runs_progress,
)


def _make_bit_bytes(design: str, part: str, payload: bytes = b"\xAA\x99\x55\x66") -> bytes:
    def _tlv(key: bytes, text: str) -> bytes:
        raw = text.encode("latin-1") + b"\x00"
        return key + struct.pack(">H", len(raw)) + raw

    header = bytearray()
    header += b"\x00\x09\x0f\xf0\x0f\xf0\x0f\xf0\x0f\xf0\x00"
    header += b"\x00\x01\x61"
    a_raw = design.encode("latin-1") + b"\x00"
    header += struct.pack(">H", len(a_raw)) + a_raw
    header += _tlv(b"b", part)
    header += _tlv(b"c", "2026/12/07")
    header += _tlv(b"d", "11:00:00")
    header += b"e" + struct.pack(">I", len(payload))
    header += payload
    return bytes(header)


# ---------------------------------------------------------------------------
# UX-01: 230T8H pblock_1 真实利用率提取 & 缺 pblock 告警
# ---------------------------------------------------------------------------


def test_ux01_pblock1_utilization_extraction_and_fmk230t_warning(tmp_path: Path):
    proj = tmp_path / "PRJ_230T"
    impl = proj / "PRJ_230T.runs" / "impl_1"
    impl.mkdir(parents=True)
    xpr = proj / "PRJ_230T.xpr"
    xpr.write_text(
        '<Project Version="7" Minor="60" Path="PRJ_230T.xpr">\n'
        '  <Configuration><Option Name="Part" Val="xc7k325t_fmk230tffg676-2"/></Configuration>\n'
        '  <FileSets><FileSet Name="sources_1" Type="DesignSrcs">'
        '<Config><Option Name="TopModule" Val="TOP_230T"/></Config>'
        "</FileSet></FileSets>\n"
        "</Project>\n",
        encoding="utf-8",
    )
    (impl / ".vivado.end.rst").write_text("ok", encoding="utf-8")
    (impl / "TOP_230T_utilization_placed.rpt").write_text(
        "| Site Type | Used | Fixed | Prohibited | Available | Util% |\n"
        "| Slice LUTs | 101600 | 0 | 0 | 203800 | 49.85 |\n"
        "| Slice | 29000 | 0 | 0 | 50950 | 56.92 |\n"
        "| Block RAM Tile | 300 | 0 | 0 | 445 | 67.42 |\n"
        "| DSPs | 547 | 0 | 0 | 840 | 65.12 |\n",
        encoding="utf-8",
    )

    # 1. 无 pblock_1 报告时，summarize_build_target 必须告警防假余量陷阱
    s1 = summarize_build_target(xpr)
    assert "pblock_warning" in s1
    assert "pblock_1" in s1["pblock_warning"]

    # 2. 存在 pblock_1 报告时，单独提取真实 pblock_util（97.3% Slice）
    (impl / "pblock1_util.rpt").write_text(
        "Command: report_utilization -pblocks [get_pblocks pblock_1]\n"
        "Pblock: pblock_1\n"
        "| Site Type | Used | Fixed | Prohibited | Available | Util% |\n"
        "| Slice LUTs | 101600 | 0 | 0 | 145400 | 69.88 |\n"
        "| Slice | 35368 | 0 | 0 | 36350 | 97.30 |\n"
        "| Block RAM Tile | 300 | 0 | 0 | 325 | 92.31 |\n"
        "| DSPs | 547 | 0 | 0 | 600 | 91.17 |\n",
        encoding="utf-8",
    )
    s2 = summarize_build_target(xpr)
    assert "pblock_warning" not in s2
    assert s2["pblock_util"]["slice"]["pct"] == 97.3
    assert s2["pblock_util"]["bram"]["pct"] == 92.31
    assert s2["pblock_util"]["dsp"]["pct"] == 91.17


# ---------------------------------------------------------------------------
# UX-02: Windows Commit Limit (FreeVirtualMemory) 监控、-jobs 推荐与 0xC0000374 诊断
# ---------------------------------------------------------------------------


def test_ux02_commit_limit_warning_watch_and_crash_forensics(monkeypatch):
    assert recommended_vivado_jobs(1.84, cpu_count=16) == 2
    assert recommended_vivado_jobs(9.0, cpu_count=16) == 4
    assert recommended_vivado_jobs(24.0, cpu_count=16) == 8

    # 物理内存充裕（21.5 GB 可用），但虚拟提交仅剩 1.84 GB -> 必须触发 [MEM] 警告与 -jobs 2
    warn = format_memory_guard_warning(
        {
            "ram_total_gb": 64.0,
            "ram_used_gb": 42.5,
            "ram_avail_gb": 21.5,
            "ram_pct": 66.4,
            "commit_total_gb": 72.0,
            "commit_used_gb": 70.16,
            "commit_avail_gb": 1.84,
            "commit_pct": 97.4,
            "vivado_count": 1,
        }
    )
    assert "[MEM]" in warn
    assert "0xC0000374" in warn
    assert "-jobs 2" in warn

    # Watch 引擎在物理内存健康但 commit_avail_gb < 2.5 时连续 2 次触发危急
    monkeypatch.setattr(
        "vivado_mcp.watch_engine.get_host_memory",
        lambda: {
            "ram_total_gb": 64.0,
            "ram_avail_gb": 21.5,
            "ram_pct": 66.0,
            "commit_avail_gb": 1.8,
        },
    )
    tracker = LogWatchState(started_monotonic=0.0, stall_seconds=60, mem_guard=True)
    c1, _, _ = tracker.check_memory()
    c2, _, _ = tracker.check_memory()
    assert c1 is False and c2 is True


@pytest.mark.asyncio
async def test_ux02_heap_commit_crash_exit_code_forensics(tmp_path: Path, monkeypatch):
    reg = BatchJobRegistry(jobs_dir=tmp_path / "jobs")
    job = BatchJob(
        job_id="j1",
        kind="batch_tcl",
        status="failed",
        started_at=0.0,
        exit_code=3221226356,
        log_path=str(tmp_path / "vivado.log"),
        vivado_path="C:/Xilinx/Vivado/2024.2/bin/vivado.bat",
    )
    monkeypatch.setattr("vivado_mcp.batch_jobs.inspect_vivado_init_files", lambda *a, **k: [])
    monkeypatch.setattr(
        "vivado_mcp.batch_jobs.query_windows_crash_events",
        lambda *a, **k: ("ok", "", 0, []),
    )
    forensics = await reg._collect_failure_forensics(job, [], [])
    assert forensics["silent_exit_suspected"] is True
    assert "0xC0000374" in forensics["reason"]
    assert "launch_runs -jobs" in forensics["reason"]
    assert "maxThreads 4" in forensics["reason"]


# ---------------------------------------------------------------------------
# UX-03 & UX-07: 命名 Toolchain Profile 隔离注入 & UTF-8 BOM 自动剥离 & ASCII 沙盒
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ux03_ux07_profile_env_isolation_bom_strip_and_ascii_sandbox(
    tmp_path: Path, monkeypatch
):
    fake_viv = tmp_path / "fmsh_2022_1" / "bin" / "vivado.bat"
    fake_viv.parent.mkdir(parents=True)
    fake_viv.write_text("@echo off\n", encoding="utf-8")

    prof_toml = tmp_path / "profiles.toml"
    prof_toml.write_text(
        "[profiles.fmsh_230t_test]\n"
        f'vivado_path = "{fake_viv.as_posix()}"\n'
        'vendor = "fmsh"\n'
        "[profiles.fmsh_230t_test.env]\n"
        'JFM_PATH = "C:/FDW/kits"\n'
        'FMSH_HWDT_PATCH = "1"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OTTER_VIVADO_PROFILES_FILE", str(prof_toml))

    profiles = list_toolchain_profiles()
    assert any(p["name"] == "fmsh_230t_test" and p["vendor"] == "fmsh" for p in profiles)

    prof = resolve_toolchain_profile("fmsh_230t_test")
    env_merged = merge_profile_env({"PATH": "C:/Windows"}, prof)
    assert env_merged["JFM_PATH"] == "C:/FDW/kits"
    assert env_merged["FMSH_HWDT_PATCH"] == "1"
    assert "JFM_PATH" not in os.environ or os.environ["JFM_PATH"] != "C:/FDW/kits"

    # UTF-8 BOM 自动剥离（不改动原脚本）
    bom_tcl = tmp_path / "with_bom.tcl"
    bom_tcl.write_bytes(b"\xef\xbb\xbfset x 1\nputs $x\n")
    clean_tcl, stripped = strip_utf8_bom_to_copy(bom_tcl, tmp_path / "job_work")
    assert stripped is True
    assert not clean_tcl.read_bytes().startswith(b"\xef\xbb\xbf")
    assert bom_tcl.read_bytes().startswith(b"\xef\xbb\xbf")

    # 端到端通过 start_batch_tcl 核对 BOM 剥离 + profile 隔离 env 透传
    seen: dict[str, object] = {}

    async def _fake_spawn(command, cwd_path, env):
        seen["command"] = list(command)
        seen["env"] = dict(env)

        class _FakeProc:
            pid = 99999
            stdout = None
            stderr = None

            async def wait(self):
                return 0

        return _FakeProc()

    reg = BatchJobRegistry(jobs_dir=tmp_path / "jobs")
    monkeypatch.setattr(reg, "_spawn_process", _fake_spawn)
    job = await reg.start_batch_tcl(tcl_file=str(bom_tcl), profile="fmsh_230t_test")
    assert seen["env"]["JFM_PATH"] == "C:/FDW/kits"
    cmd_str = " ".join(seen["command"])
    assert "nobom_with_bom.tcl" in cmd_str
    await reg.wait_job(job.job_id, timeout_seconds=5)

    # 纯 ASCII 沙盒 + 回拷到中文目录
    monkeypatch.setenv("OTTER_VIVADO_CACHE_DIR", str(tmp_path / "ascii_cache"))
    sb = allocate_ascii_sandbox("exp_230t")
    assert str(sb).isascii()
    (sb / "timing.rpt").write_text("WNS +0.2\n", encoding="utf-8")
    zh_dest = tmp_path / "99_垃圾堆" / "20261207_验证"
    copied = sync_sandbox_outputs(sb, zh_dest)
    assert len(copied) == 1
    assert (zh_dest / "timing.rpt").read_text(encoding="utf-8") == "WNS +0.2\n"


# ---------------------------------------------------------------------------
# UX-04 & UX-05: 复微乱码日志过滤、.vds/.vdi 优先 & watch 联动子 run 心跳
# ---------------------------------------------------------------------------


def test_ux04_ux05_noise_filter_preferred_vds_and_child_run_heartbeats(tmp_path: Path):
    noisy = "\n".join(["Unrecognized character"] * 50 + ["INFO: [Synth 8-6157] ok"])
    clean_text, dropped = filter_vendor_log_noise(noisy)
    assert dropped == 50
    assert "INFO: [Synth 8-6157] ok" in clean_text
    assert is_fmsh_noise_line("Unrecognized character") is True

    runs = tmp_path / "demo.runs"
    ooc1 = runs / "clk_wiz_0_synth_1"
    ooc2 = runs / "mig_0_synth_1"
    synth = runs / "synth_1"
    for d in (ooc1, ooc2, synth):
        d.mkdir(parents=True)
    (ooc1 / ".vivado.begin.rst").write_text("1", encoding="utf-8")
    (ooc1 / ".vivado.end.rst").write_text("1", encoding="utf-8")
    (ooc2 / ".vivado.begin.rst").write_text("1", encoding="utf-8")
    (synth / ".vivado.begin.rst").write_text("1", encoding="utf-8")
    (synth / "runme.log").write_text(
        "\n".join(["Unrecognized character"] * 30 + ["ERROR: [Fake 1-1] noise"]),
        encoding="utf-8",
    )
    (synth / "TOP.vds").write_text(
        "Starting RTL Elaboration\n"
        "Start Technology Mapping\n"
        "WARNING: [Synth 8-3848] Net foo has no driver\n",
        encoding="utf-8",
    )

    pref = pick_preferred_run_log(synth)
    assert pref is not None and pref.name == "TOP.vds"

    parsed = parse_directory_reports(synth)
    assert parsed["diagnostics"]["errors"] == 0
    assert parsed["synth_8_3848"] == 1

    # watch_engine 从批处理 Tcl 自动识别 .runs 目录并汇报 OOC 1/2 + synth_1 阶段
    batch_tcl = tmp_path / "run_all.tcl"
    batch_tcl.write_text(
        f'open_project "{(tmp_path / "demo.xpr").as_posix()}"\nlaunch_runs synth_1 -jobs 2\n',
        encoding="utf-8",
    )
    rdirs = extract_runs_dirs_from_tcl(batch_tcl)
    assert rdirs == [runs]
    child_res = scan_child_runs_progress(rdirs)
    assert child_res is not None
    child_text, child_mtime = child_res
    assert "OOC 1/2" in child_text
    assert "synth_1:" in child_text
    assert child_mtime > 0


# ---------------------------------------------------------------------------
# UX-06: Hook 链式防踩踏
# ---------------------------------------------------------------------------


def test_ux06_chained_hook_wrapper_and_strategy_first_tcl(tmp_path: Path):
    wrap_path = tmp_path / "chained.tcl"
    body = build_chained_hook_tcl(
        ["E:/proj/scripts/stage_roms.tcl", "C:/FDW/kits/ip_patch/synth_pre.tcl"],
        output_path=wrap_path,
    )
    assert wrap_path.is_file()
    assert body.index("stage_roms.tcl") < body.index("synth_pre.tcl")

    safe_tcl = build_safe_strategy_and_hook_tcl(
        run_name="impl_1",
        strategy="Performance_ExplorePostRoutePhysOpt",
        step_hook_prop="STEPS.OPT_DESIGN.TCL.PRE",
        extra_hook="C:/FDW/kits/opt_pre.tcl",
        wrapper_dir="E:/proj/scripts/vivado",
    )
    assert safe_tcl.index("set_property strategy") < safe_tcl.index("STEPS.OPT_DESIGN.TCL.PRE")
    assert "VMCP_HOOK_CHAINED:" in safe_tcl


# ---------------------------------------------------------------------------
# UX-08: parse_xpr 工具版本 + MIG .prj <TargetFPGA> 一致性预检
# ---------------------------------------------------------------------------


def test_ux08_parse_xpr_product_version_and_mig_target_fpga_check(tmp_path: Path):
    proj = tmp_path / "PRJ_MIG"
    (proj / "scripts").mkdir(parents=True)
    xpr = proj / "PRJ_MIG.xpr"
    xpr.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!-- Product Version: Vivado v2022.1 (64-bit) -->\n"
        '<Project Version="7" Minor="60" Path="PRJ_MIG.xpr">\n'
        '  <Configuration><Option Name="Part" Val="xc7k325t_fmk230tffg676-2"/></Configuration>\n'
        "  <FileSets/>\n  <Runs/>\n</Project>\n",
        encoding="utf-8",
    )
    (proj / "scripts" / "MIG_DDR3.prj").write_text(
        "<Project><TargetFPGA>xc7k325ti-fbg676/-2L</TargetFPGA></Project>\n",
        encoding="utf-8",
    )
    cfg = parse_xpr(str(xpr))
    assert cfg.product_version == "2022.1"
    assert len(cfg.mig_checks) == 1
    assert cfg.mig_checks[0]["compatible"] is False
    assert "xc7k325t-ffg676/-2" in str(cfg.mig_checks[0]["hint"])
    txt = format_xpr(cfg)
    assert "Vivado 2022.1" in txt
    assert "[MISMATCH]" in txt


# ---------------------------------------------------------------------------
# UX-09: parse_bit_header 支持复旦微补丁位流（Part=JFM7K230T8 / UserID / Patched=VCCM）
# ---------------------------------------------------------------------------


def test_ux09_parse_bit_header_fmsh_patched_bitstream(tmp_path: Path):
    fmsh_bit = tmp_path / "XC7K325_TOP_fmk230t_hwm_patch.bit"
    fmsh_bit.write_bytes(
        _make_bit_bytes(
            "XC7K325_TOP;UserID=0x54021027;Patched=VCCM;Version=2022.1",
            "JFM7K230T8",
        )
    )
    hdr = parse_bit(str(fmsh_bit))
    assert hdr.vendor == "fmsh"
    assert hdr.part_raw == "JFM7K230T8"
    assert hdr.part_normalized == "JFM7K230T8"  # 绝不误加 xc 前缀
    assert hdr.user_id == "0x54021027"
    assert hdr.patched == "VCCM"
    assert hdr.payload_complete is True
    txt = format_bit(hdr)
    assert "FMSH" in txt
    assert "0x54021027" in txt
    assert "VCCM" in txt

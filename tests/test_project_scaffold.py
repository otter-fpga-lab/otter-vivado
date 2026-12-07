"""project_scaffold（统一建仓、.xpr 相对路径修正、Download 签出）及扩展卫生体检测试。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from vivado_mcp.project_layout import (
    inspect_layout_hygiene,
    resolve_layout,
)
from vivado_mcp.project_scaffold import (
    derive_top_name,
    inspect_xpr_path_drift,
    normalize_xpr_project_path,
    promote_artifacts,
    scaffold_vivado_project,
    validate_project_name,
)


def test_derive_top_name_and_ug895_validation():
    assert derive_top_name("PRJ_GMAX3405_XCZU7EV", "xczu7ev-ffvc1156-2-i") == "XCZU7EV_TOP"
    assert derive_top_name("PRJ_GMAX3405_XC7K325", "xc7k325tifbg676-2L") == "XC7K325_TOP"
    assert derive_top_name("Prj_Flash", "xc7a50tcsg324-1") == "XC7A50T_TOP"
    assert derive_top_name("PRJ_DEMO", "") == "DEMO_TOP"
    assert validate_project_name("PRJ_K7_DBG") == "PRJ_K7_DBG"
    with pytest.raises(ValueError, match="UG895"):
        validate_project_name("01_bad")
    with pytest.raises(ValueError, match="UG895"):
        validate_project_name("中文工程")


def test_scaffold_vivado_project_creates_flat_native_layout(tmp_path: Path):
    proj_dir = tmp_path / "PRJ_CAM_XC7K325"
    res = scaffold_vivado_project(
        proj_dir,
        part="xc7k325tifbg676-2L",
        with_vitis=True,
        create_xpr=False,
    )
    assert res["project_name"] == "PRJ_CAM_XC7K325"
    assert res["top_name"] == "XC7K325_TOP"
    assert res["xpr"] is None
    assert res["xpr_created"] is False

    # 顶层位于 sources_1/new 第一层，无强制 vendor/、无 Download/archive/、无 Debug/references/
    top_file = proj_dir / "PRJ_CAM_XC7K325.srcs" / "sources_1" / "new" / "XC7K325_TOP.sv"
    assert top_file.is_file()
    assert "module XC7K325_TOP" in top_file.read_text(encoding="utf-8")
    assert not (proj_dir / "PRJ_CAM_XC7K325.srcs" / "sources_1" / "new" / "vendor").exists()
    assert not (proj_dir / "Download" / "archive").exists()
    assert not (proj_dir / "Debug" / "references").exists()

    assert (proj_dir / "PRJ_CAM_XC7K325.srcs" / "constrs_1" / "new" / "XC7K325_PINS.xdc").is_file()
    assert (proj_dir / "PRJ_CAM_XC7K325.srcs" / "sim_1" / "new" / "tb_xc7k325_top.sv").is_file()
    assert (proj_dir / "scripts" / "vivado" / "create_project.tcl").is_file()
    assert (proj_dir / "scripts" / "sim").is_dir()
    assert (proj_dir / "Download" / "README.md").is_file()
    assert (proj_dir / "Debug" / "README.md").is_file()
    assert (proj_dir / "otter-vivado.toml").is_file()
    assert (proj_dir / ".gitignore").is_file()
    assert (proj_dir / "Vitis" / ".gitignore").is_file()

    # 再次直接创建应保护非空目录；传 allow_existing_dir=True 不覆盖已有顶层源码
    top_file.write_text("// user custom top\n", encoding="utf-8")
    with pytest.raises(FileExistsError, match="非空"):
        scaffold_vivado_project(proj_dir, part="xc7k325tifbg676-2L")
    res2 = scaffold_vivado_project(
        proj_dir, part="xc7k325tifbg676-2L", with_vitis=True, allow_existing_dir=True
    )
    assert str(top_file) in res2["skipped_existing"]
    assert top_file.read_text(encoding="utf-8") == "// user custom top\n"

    # 生成的骨架通过卫生体检零告警
    hygiene = inspect_layout_hygiene(resolve_layout(proj_dir))
    assert hygiene == []


def test_normalize_xpr_project_path_preserves_formatting(tmp_path: Path):
    xpr = tmp_path / "PRJ_DEMO.xpr"
    original = (
        '<?xml version="1.0" encoding="UTF-8"?>\r\n'
        '<Project Version="7" Minor="71" Path="E:/Huatai/demo/PRJ_DEMO.xpr">\r\n'
        '  <Option Name="TopModule" Val="XC7K325_TOP"/>\r\n'
        "</Project>\r\n"
    )
    xpr.write_bytes(original.encode("utf-8"))

    drift = inspect_xpr_path_drift(xpr)
    assert drift is not None
    assert drift["recorded_path"] == "E:/Huatai/demo/PRJ_DEMO.xpr"
    assert drift["expected_path"] == "PRJ_DEMO.xpr"

    chk = normalize_xpr_project_path(xpr, check_only=True)
    assert chk["drifted"] is True and chk["changed"] is False
    assert "E:/Huatai/demo/PRJ_DEMO.xpr" in xpr.read_text(encoding="utf-8")

    fixed = normalize_xpr_project_path(xpr, check_only=False)
    assert fixed["drifted"] is True and fixed["changed"] is True
    assert fixed["after"] == "PRJ_DEMO.xpr"
    raw_after = xpr.read_bytes()
    assert b"\r\n" in raw_after
    assert b'Path="PRJ_DEMO.xpr"' in raw_after
    assert inspect_xpr_path_drift(xpr) is None

    # 幂等再次执行不改动
    again = normalize_xpr_project_path(xpr, check_only=False)
    assert again["drifted"] is False and again["changed"] is False


def test_promote_artifacts_overwrite_current_and_flat_label_snapshot(tmp_path: Path):
    proj_dir = tmp_path / "PRJ_TEST"
    scaffold_vivado_project(proj_dir, part="xczu7ev-ffvc1156-2-i")
    xpr = proj_dir / "PRJ_TEST.xpr"
    xpr.write_text(
        '<Project Version="7" Path="E:/abs/PRJ_TEST.xpr"></Project>\n',
        encoding="utf-8",
    )
    impl_dir = proj_dir / "PRJ_TEST.runs" / "impl_1"
    impl_dir.mkdir(parents=True)
    (impl_dir / "XCZU7EV_TOP.bit").write_bytes(b"BIT-V1")
    (impl_dir / "XCZU7EV_TOP.ltx").write_bytes(b"LTX-V1")
    (impl_dir / "XCZU7EV_TOP.xsa").write_bytes(b"XSA-V1")

    # 1. 签出当前版到 Download/ 根（默认覆盖 + 更新 README.md + 还原 .xpr 相对路径）
    r1 = promote_artifacts(proj_dir, note="首次上板基线", normalize_xpr=True)
    assert r1["label"] == "current"
    assert len(r1["promoted"]) == 3
    assert (proj_dir / "Download" / "XCZU7EV_TOP.bit").read_bytes() == b"BIT-V1"
    assert (proj_dir / "Download" / "XCZU7EV_TOP.xsa").read_bytes() == b"XSA-V1"
    assert r1["xpr_normalized"]["changed"] is True
    readme = (proj_dir / "Download" / "README.md").read_text(encoding="utf-8")
    assert "首次上板基线" in readme
    assert "[XCZU7EV_TOP.bit](XCZU7EV_TOP.bit)" in readme

    # 2. 再次更新当前版：原位覆盖且 README.md 同文件行原地更新不重复
    (impl_dir / "XCZU7EV_TOP.bit").write_bytes(b"BIT-V2-UPDATED")
    promote_artifacts(proj_dir, note="修复时序覆盖版")
    assert (proj_dir / "Download" / "XCZU7EV_TOP.bit").read_bytes() == b"BIT-V2-UPDATED"
    readme2 = (proj_dir / "Download" / "README.md").read_text(encoding="utf-8")
    assert readme2.count("[XCZU7EV_TOP.bit](") == 1
    assert "修复时序覆盖版" in readme2

    # 3. 带 label 签出：直接平铺 Download/<label>/（无 archive/），默认拒绝重复覆盖
    r3 = promote_artifacts(proj_dir, label="20261207_150m", note="150M 实测对比")
    snap_bit = proj_dir / "Download" / "20261207_150m" / "XCZU7EV_TOP.bit"
    assert snap_bit.is_file()
    assert not (proj_dir / "Download" / "archive").exists()
    assert r3["target_dir"] == str(proj_dir / "Download" / "20261207_150m")
    readme3 = (proj_dir / "Download" / "README.md").read_text(encoding="utf-8")
    assert "[20261207_150m/XCZU7EV_TOP.bit](20261207_150m/XCZU7EV_TOP.bit)" in readme3

    with pytest.raises(FileExistsError, match="已存在"):
        promote_artifacts(proj_dir, label="20261207_150m", note="dup")

    # 非法嵌套标签被拒
    with pytest.raises(ValueError, match="单层目录名"):
        promote_artifacts(proj_dir, label="archive/v1")


def test_extended_hygiene_detects_real_clutter_and_stays_read_only(tmp_path: Path):
    proj_dir = tmp_path / "PRJ_MESSY"
    proj_dir.mkdir()
    xpr = proj_dir / "PRJ_MESSY.xpr"
    xpr.write_text(
        '<Project Version="7" Path="E:/old/PRJ_MESSY.xpr">\n'
        '  <Option Name="TopModule" Val="XC7K325_DBG_TOP"/>\n'
        "</Project>\n",
        encoding="utf-8",
    )
    # 1. 根目录仿真日志残留
    (proj_dir / "xelab.log").write_text("log", encoding="utf-8")
    (proj_dir / "tight_setup_hold_pins.txt").write_text("pins", encoding="utf-8")
    # 2. sim_1 中混入 questa_ 运行库
    (proj_dir / "PRJ_MESSY.srcs" / "sim_1" / "questa_cam_sync").mkdir(parents=True)
    # 3. 顶层埋在子目录而非 sources_1/new 根
    nested_top = proj_dir / "PRJ_MESSY.srcs" / "sources_1" / "new" / "dbg" / "XC7K325_DBG_TOP.sv"
    nested_top.parent.mkdir(parents=True)
    nested_top.write_text("module XC7K325_DBG_TOP; endmodule\n", encoding="utf-8")
    # 4. Download/ 有交付物但无 README.md
    dl = proj_dir / "Download"
    dl.mkdir()
    (dl / "XC7K325_DBG_TOP.bit").write_bytes(b"BIT")
    # 5. otter-vivado.toml 写死一次性日期垃圾堆路径
    (proj_dir / "otter-vivado.toml").write_text(
        '[layout]\ndebug_dir = "../../99_垃圾堆/20261117_temp"\n',
        encoding="utf-8",
    )

    hygiene = inspect_layout_hygiene(resolve_layout(xpr))
    by_kind = {item["kind"]: item for item in hygiene}
    assert "root_sim_log_clutter" in by_kind
    assert "sim_source_runtime_pollution" in by_kind
    assert "xpr_absolute_path_drift" in by_kind
    assert "top_rtl_not_at_root" in by_kind
    assert by_kind["top_rtl_not_at_root"]["severity"] == "info"
    assert "download_missing_manifest" in by_kind
    assert "dated_trash_in_config" in by_kind

    # 补充未登记该文件的 README.md -> 降级为 download_undocumented_files info
    (dl / "README.md").write_text("# Download\n暂无记录\n", encoding="utf-8")
    hygiene2 = inspect_layout_hygiene(resolve_layout(xpr))
    by_kind2 = {item["kind"]: item for item in hygiene2}
    assert "download_missing_manifest" not in by_kind2
    assert by_kind2["download_undocumented_files"]["severity"] == "info"


async def test_mcp_scaffold_and_promote_tools(tmp_path: Path):
    from tests.test_debug_design_tools import call, context

    proj_dir = tmp_path / "PRJ_MCP_DEMO"
    res = await call(
        "scaffold_vivado_project",
        {"project_dir": str(proj_dir), "part": "xc7k325tifbg676-2L", "with_vitis": True},
        context(),
    )
    assert res["project_name"] == "PRJ_MCP_DEMO"
    assert res["top_name"] == "XC7K325_TOP"

    xpr = proj_dir / "PRJ_MCP_DEMO.xpr"
    xpr.write_text('<Project Version="7" Path="C:/abs/PRJ_MCP_DEMO.xpr"/>\n', encoding="utf-8")
    norm = await call(
        "promote_vivado_artifacts",
        {"project": str(xpr), "files": [], "normalize_xpr": True},
        context(),
    )
    assert norm["changed"] is True
    assert norm["after"] == "PRJ_MCP_DEMO.xpr"


def test_cli_init_promote_and_normalize_xpr(tmp_path: Path):
    proj_dir = tmp_path / "PRJ_CLI_TEST"
    r_init = subprocess.run(
        [
            sys.executable, "-m", "vivado_mcp", "init-project",
            str(proj_dir), "--part", "xc7k325tifbg676-2L", "--with-vitis",
        ],
        capture_output=True, text=True, check=False,
    )
    assert r_init.returncode == 0, r_init.stderr
    data = json.loads(r_init.stdout)
    assert data["top_name"] == "XC7K325_TOP"

    xpr = proj_dir / "PRJ_CLI_TEST.xpr"
    xpr.write_text('<Project Path="E:/abs/PRJ_CLI_TEST.xpr"/>\n', encoding="utf-8")
    r_chk = subprocess.run(
        [sys.executable, "-m", "vivado_mcp", "normalize-xpr", str(xpr), "--check"],
        capture_output=True, text=True, check=False,
    )
    assert r_chk.returncode == 1

    r_fix = subprocess.run(
        [sys.executable, "-m", "vivado_mcp", "normalize-xpr", str(xpr)],
        capture_output=True, text=True, check=False,
    )
    assert r_fix.returncode == 0, r_fix.stderr
    assert json.loads(r_fix.stdout)["changed"] is True

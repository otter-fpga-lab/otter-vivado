"""create_project -force 防清空 .srcs 护栏、安全保树模板、子 run 发现与控制台提示测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from vivado_mcp import batch_jobs, local_batch
from vivado_mcp.project_layout import resolve_layout
from vivado_mcp.project_scaffold import scaffold_vivado_project
from vivado_mcp.server import _looks_like_create_project_exists, _safe_execute
from vivado_mcp.tcl_guards import check_destructive_create_project
from vivado_mcp.tools import batch_tools, tcl_tools
from vivado_mcp.vivado.tcl_utils import TclResult
from vivado_mcp.watch_engine import discover_job_runs_dirs


def _make_populated_srcs(root: Path, proj_name: str = "PRJ_DEBUG_XC7K325") -> Path:
    srcs = root / f"{proj_name}.srcs"
    top = srcs / "sources_1" / "new" / "XC7K325_DBG_TOP.sv"
    top.parent.mkdir(parents=True, exist_ok=True)
    top.write_text("module XC7K325_DBG_TOP; endmodule\n", encoding="utf-8")
    xdc = srcs / "constrs_1" / "new" / "PINS.xdc"
    xdc.parent.mkdir(parents=True, exist_ok=True)
    xdc.write_text("# pins\n", encoding="utf-8")
    return srcs


def test_guard_blocks_parameterized_out_dir_pointing_to_populated_srcs(tmp_path: Path):
    """复现 CodeBuddy 事故：build_debug.tcl + -out_dir 指向含 .srcs 的工程根必须拦截。"""
    proj = tmp_path / "PRJ_DEBUG_XC7K325"
    srcs = _make_populated_srcs(proj, "PRJ_DEBUG_XC7K325")
    tcl = """
    namespace eval k7_debug_build {
        proc build {build_dir part} {
            set project_name PRJ_DEBUG_XC7K325
            create_project $project_name $build_dir -part $part -force
        }
    }
    """
    hit = check_destructive_create_project(
        tcl,
        cwd=proj,
        tcl_args=["-target", "k7_325ti", "-ddr_width", "32", "-out_dir", str(proj)],
    )
    assert hit is not None
    assert srcs in hit.srcs_dirs
    msg = hit.format_error()
    assert "[GUARD]" in msg
    assert "XC7K325_DBG_TOP.sv" in msg
    assert "allow_destructive_create_project=True" in msg


def test_guard_blocks_literal_braced_path_with_spaces_and_cwd_variants(tmp_path: Path):
    proj = tmp_path / "dir with space" / "PRJ_A"
    _make_populated_srcs(proj, "PRJ_A")

    # 1. 花括号路径 + 前置 -force
    hit1 = check_destructive_create_project(
        f"create_project -force PRJ_A {{{proj.as_posix()}}} -part xc7k325t"
    )
    assert hit1 is not None

    # 2. 相对 "." 与 [pwd] 与省略目录参数均落到 cwd
    for cmd in (
        "create_project PRJ_A . -part xc7k325t -force",
        "create_project PRJ_A [pwd] -part xc7k325t -force",
        "create_project PRJ_A -part xc7k325t -force",
    ):
        assert check_destructive_create_project(cmd, cwd=proj) is not None, cmd


def test_guard_respects_open_project_branch_and_safe_cases(tmp_path: Path):
    proj = tmp_path / "PRJ_COND"
    _make_populated_srcs(proj, "PRJ_COND")
    clean_build = proj / "scripts" / "build" / "x32"
    clean_build.mkdir(parents=True)

    # 1. 有 open_project 分支但 .xpr 尚未生成 -> 仍会落入 create_project -force -> 必须拦截
    cond_tcl = """
    if {[file isfile $xpr]} {
        open_project $xpr
    } else {
        create_project $name $build_dir -part $part -force
    }
    """
    assert check_destructive_create_project(
        cond_tcl, cwd=proj, tcl_args=["-out_dir", str(proj)]
    ) is not None

    # 2. 同目录 .xpr 已存在 + 有 open_project 分支 -> 走打开分支 -> 安全放行
    (proj / "PRJ_COND.xpr").write_text("<Project/>", encoding="utf-8")
    assert check_destructive_create_project(
        cond_tcl, cwd=proj, tcl_args=["-out_dir", str(proj)]
    ) is None

    # 3. 但若无 open_project（无条件 create_project -force），即使 .xpr 存在也必须拦截
    uncond_tcl = f"create_project PRJ_COND {{{proj.as_posix()}}} -part xc7k325t -force"
    assert check_destructive_create_project(uncond_tcl) is not None

    # 4. -out_dir 明确重定向到空构建目录（即使 cwd 是工程根）-> 安全放行
    param_tcl = "create_project $name $build_dir -part $part -force"
    assert check_destructive_create_project(
        param_tcl, cwd=proj, tcl_args=["-out_dir", str(clean_build)]
    ) is None

    # 5. -in_memory / 不带 -force / 注释 / proc 定义 / puts 文本 -> 安全放行
    safe_snippets = [
        "create_project -in_memory -part xc7k325t -force",
        f"create_project PRJ_COND {{{proj.as_posix()}}} -part xc7k325t",
        f"# create_project PRJ_COND {{{proj.as_posix()}}} -force",
        "proc create_project {name dir args} { puts $name }",
        f'puts "do not run create_project PRJ_COND {proj.as_posix()} -force"',
    ]
    for code in safe_snippets:
        assert check_destructive_create_project(code, cwd=proj) is None, code


def test_scaffold_generated_create_project_tcl_has_atomic_preserve_and_passes_guard(
    tmp_path: Path,
):
    proj = tmp_path / "PRJ_SAFE_TPL"
    res = scaffold_vivado_project(proj, part="xc7k325tifbg676-2L", create_xpr=False)
    tcl_text = Path(res["create_tcl"]).read_text(encoding="utf-8")
    assert "vmcp_preserve_" in tcl_text
    assert "_restore_srcs" in tcl_text
    assert "file rename -- $_srcs_dir $_srcs_stash" in tcl_text
    # 自身带安全保树，即使通过 run_batch_tcl + -force 执行也不误拦截
    assert check_destructive_create_project(
        tcl_text, cwd=proj, tcl_args=["-force"]
    ) is None


async def test_run_batch_tcl_guard_and_console_hint(monkeypatch, tmp_path: Path):
    from tests.test_batch_jobs import _call_tool_json, _FakeBatchProcess, _make_context

    ctx, app_ctx = _make_context(monkeypatch, tmp_path)
    monkeypatch.setattr(
        batch_jobs, "find_vivado", lambda p=None: "C:/Xilinx/Vivado/2024.2/bin/vivado.bat"
    )
    monkeypatch.setattr(batch_tools, "_collect_memory_warning", AsyncMock(return_value=""))

    proj = tmp_path / "PRJ_GUARD"
    _make_populated_srcs(proj, "PRJ_GUARD")
    tcl_file = proj / "build.tcl"
    tcl_file.write_text("create_project $name $dir -part xc7k325t -force\n", encoding="utf-8")

    spawned = []

    async def fake_spawn(command, cwd, env):
        spawned.append(command)
        log_file = Path(command[command.index("-log") + 1])
        log_file.write_text("Phase 1 Starting\n", encoding="utf-8")
        return _FakeBatchProcess(returncode=0, delay=5.0)

    monkeypatch.setattr(app_ctx.batch_jobs, "_spawn_process", fake_spawn)

    # 1. 默认拦截，不启动 Vivado 子进程
    blocked = await _call_tool_json(
        "run_batch_tcl",
        {
            "tcl_file": str(tcl_file),
            "tcl_args": ["-out_dir", str(proj)],
            "cwd": str(proj),
            "wait": False,
        },
        ctx,
    )
    assert "error" in blocked
    assert "[GUARD]" in blocked["error"]
    assert spawned == []

    # 2. 显式放行 + 运行中返回 console_hint
    app_ctx.console_shared_url = "http://127.0.0.1:18765/"
    allowed = await _call_tool_json(
        "run_batch_tcl",
        {
            "tcl_file": str(tcl_file),
            "tcl_args": ["-out_dir", str(proj)],
            "cwd": str(proj),
            "wait": False,
            "allow_destructive_create_project": True,
        },
        ctx,
    )
    assert allowed["status"] == "running"
    assert "http://127.0.0.1:18765/" in allowed.get("console_hint", "")
    assert len(spawned) == 1

    await app_ctx.batch_jobs.close()


async def test_run_tcl_and_safe_tcl_block_destructive_create_project(monkeypatch, tmp_path: Path):
    proj = tmp_path / "PRJ_TCL_GUARD"
    _make_populated_srcs(proj, "PRJ_TCL_GUARD")

    session = AsyncMock()
    session.session_id = "default"
    session.cwd = str(proj)
    session.execute = AsyncMock(return_value=TclResult(output="ok", return_code=0, is_error=False))
    monkeypatch.setattr(tcl_tools, "_require_session", AsyncMock(return_value=session))

    out1 = await tcl_tools.run_tcl(
        command=f"create_project PRJ_TCL_GUARD {{{proj.as_posix()}}} -part xc7k325t -force",
        ctx=None,
    )
    assert out1.startswith("[ERROR] [GUARD]")
    assert session.execute.call_count == 0

    out2 = await tcl_tools.safe_tcl(
        template="create_project PRJ_TCL_GUARD {0} -part xc7k325t -force",
        args=[proj.as_posix()],
        ctx=None,
    )
    assert out2.startswith("[ERROR] [GUARD]")
    assert session.execute.call_count == 0

    # 显式授权放行
    out3 = await tcl_tools.run_tcl(
        command=f"create_project PRJ_TCL_GUARD {{{proj.as_posix()}}} -part xc7k325t -force",
        allow_destructive_create_project=True,
        ctx=None,
    )
    assert not out3.startswith("[ERROR]")
    assert session.execute.call_count == 1


def test_local_batch_blocks_destructive_create_project(tmp_path: Path):
    proj = tmp_path / "PRJ_LB"
    _make_populated_srcs(proj, "PRJ_LB")
    tcl = proj / "make.tcl"
    tcl.write_text("create_project PRJ_LB . -part xc7k325t -force\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"\[GUARD\]"):
        local_batch.run_local_batch(str(tcl), workspace=str(proj))


async def test_quirk_hint_warns_against_adding_force_on_common_17_53():
    err_output = (
        "ERROR: [Common 17-53] User Exception: Project already exists on disk, "
        "please use '-force' option to overwrite:\n"
        "     E:/proj/PRJ_A/PRJ_A.srcs"
    )
    assert _looks_like_create_project_exists(err_output, "create_project PRJ_A E:/proj/PRJ_A")

    session = AsyncMock()
    session.execute = AsyncMock(
        return_value=TclResult(output=err_output, return_code=1, is_error=True)
    )
    result = await _safe_execute(session, "create_project PRJ_A E:/proj/PRJ_A", 30.0, "run_tcl")
    assert err_output in result
    assert "切勿" in result and ".srcs" in result


def test_discover_job_runs_dirs_from_tcl_args_and_cwd(tmp_path: Path):
    proj = tmp_path / "PRJ_PARAM"
    runs_dir = proj / "PRJ_PARAM.runs"
    (runs_dir / "mig_synth_1").mkdir(parents=True)
    tcl_file = proj / "scripts" / "build.tcl"
    tcl_file.parent.mkdir(parents=True)
    tcl_file.write_text("launch_runs synth_1 -jobs 4\n", encoding="utf-8")

    # Tcl 中没有任何硬编码路径，仅靠 tcl_args -out_dir 与 cwd 发现 PRJ_PARAM.runs
    found = discover_job_runs_dirs(
        tcl_file,
        cwd=tmp_path,
        tcl_args=["-target", "k7_325ti", "-out_dir", str(proj)],
    )
    assert runs_dir.resolve() in [p.resolve() for p in found]

    found_cwd = discover_job_runs_dirs(tcl_file, cwd=proj)
    assert runs_dir.resolve() in [p.resolve() for p in found_cwd]


def test_project_layout_rules_include_create_project_force_redline(tmp_path: Path):
    proj = tmp_path / "PRJ_RULE"
    proj.mkdir()
    layout = resolve_layout(proj)
    assert any("create_project" in r and "-force" in r and ".srcs" in r for r in layout.rules)

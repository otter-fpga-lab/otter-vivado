"""标准化 Vivado 原生工程脚手架、.xpr 相对路径修正与 Download 交付签出。

本模块将 AMD/Xilinx Project Mode 规范（UG892/UG895/UG949）与统一工程约定固化为
GUI 与无头批处理共用的单一实现：

- 持久工程（正式应用或调试板工程）：无论通过 GUI 还是无头 Tcl 创建，均落盘同构的
  原生磁盘 ``<PRJ>.xpr``，顶层 RTL ``<CHIP>_TOP.sv/.v`` 位于
  ``<PRJ>.srcs/sources_1/new/`` 第一层，其余模块按功能自然组织。
- 仿真源码放 ``<PRJ>.srcs/sim_1/new/``，驱动脚本放 ``scripts/sim/``，运行产物
  （xsim/Questa ``work/``、日志、``*.pb``）统一落入被忽略的 ``<PRJ>.sim/``。
- 日常编译在 ``<PRJ>.runs/`` 原位覆盖；需要留存或交付的固件签出到平铺的
  ``Download/``（多版本对比/保底直接放单层 ``Download/<标签>/``，不套 ``archive/``），
  并同步更新 ``Download/README.md`` 清单。
- ``.xsa`` 硬件交接留存放 ``Download/<TOP>.xsa``，不丢在未初始化的 ``Vitis/`` 根。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from vivado_mcp.project_layout import (
    CONFIG_NAME,
    LayoutError,
    default_vivado_cwd,
    resolve_layout,
)

_UG895_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_XPR_PROJECT_PATH_RE = re.compile(
    r'(<Project\b[^>]*?\bPath=")([^"]+)(")',
    re.DOTALL,
)
_CHIP_PREFIX_RE = re.compile(
    r"^(xczu\d+[a-z]{1,2}|xc7[aksz]\d+t?|xcvu\d+p?|xcku\d+p?|xcau\d+p?|xcve\d+|xcvm\d+)",
    re.IGNORECASE,
)
_FMK_PART_RE = re.compile(r"_fmk(\d+t)", re.IGNORECASE)
_DEFAULT_ARTIFACT_SUFFIXES = (".bit", ".ltx", ".mmi", ".xsa")

_DOWNLOAD_TABLE_HEADER = (
    "| 文件 | 标签 | 字节数 | SHA-256 | Git | 时序/资源 | 用途说明 |\n"
    "| --- | --- | ---: | --- | --- | --- | --- |\n"
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_project_name(name: str) -> str:
    """按 AMD UG895 校验工程名：ASCII 字母开头，仅含字母、数字与下划线。"""
    cleaned = str(name or "").strip()
    if not _UG895_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"工程名 {cleaned!r} 不符合 AMD UG895 约定："
            "必须以英文字母开头，仅含英文字母、数字和下划线（1..64 字符）。"
        )
    return cleaned


def derive_top_name(project_name: str, part: str = "") -> str:
    """按器件名推导顶层模块名（如 xczu7ev-... -> XCZU7EV_TOP，xc7k325ti... -> XC7K325_TOP）。"""
    part_clean = str(part or "").strip()
    if part_clean:
        m = _CHIP_PREFIX_RE.match(part_clean)
        if m:
            token = m.group(1).upper()
            # 系列 7 的 325T/160T/410T 习惯简写为 XC7K325_TOP，50T/100T 保留 XC7A50T_TOP
            if re.fullmatch(r"XC7K\d{3}T", token):
                token = token[:-1]
            return f"{token}_TOP"
        fmk = _FMK_PART_RE.search(part_clean)
        if fmk:
            return f"FMK{fmk.group(1).upper()}_TOP"
    base = re.sub(r"^PRJ_", "", project_name, flags=re.IGNORECASE)
    base = re.sub(r"[^A-Za-z0-9_]+", "_", base).strip("_") or "FPGA"
    if not base[0].isalpha():
        base = f"FPGA_{base}"
    return f"{base.upper()}_TOP"


def check_path_warnings(path: Path) -> list[str]:
    """检查完整路径是否存在非 ASCII、空格或过长风险（不阻断，只提醒）。"""
    warnings: list[str] = []
    text = str(path)
    if any(ord(ch) > 127 for ch in text):
        warnings.append(
            f"完整路径含非 ASCII 字符（{text}）：部分 Vivado/Vitis/Questa "
            "工具链存在兼容风险，新工程优先使用短纯 ASCII 路径。"
        )
    if " " in text:
        warnings.append(f"完整路径含空格（{text}）：Tcl 与批处理脚本易触发转义问题。")
    if len(text) > 110:
        warnings.append(
            f"工程根路径长度已达 {len(text)} 字符："
            "Windows 下深层 IP/Vitis CMake 可能触及 250 字符限制。"
        )
    return warnings


def _render_gitignore(*, with_vitis: bool) -> str:
    lines = [
        "# Vivado 原生生成物（.xpr、.srcs 源码、.xci/.prj/.bd、scripts、"
        "Download/README.md 照常跟踪）",
        ".Xil/",
        "*.cache/",
        "*.gen/",
        "*.hw/",
        "*.ip_user_files/",
        "*.runs/",
        "*.sim/",
        "*.ioplanning/",
        "xsim.dir/",
        "*.jou",
        "*.log",
        "*.jrl",
        "*.str",
        "*.pb",
        "*.wdb",
        "*.wlf",
        "*.vcd",
        "*.fst",
        "*.dcp",
        "*.rpx",
        "hs_err_pid*",
        "tight_setup_hold_pins.txt",
        "",
        "# IP 仅跟踪配置定义，不跟踪原位生成网表",
        "*.srcs/sources_1/ip/*/*",
        "!*.srcs/sources_1/ip/*/*.xci",
        "!*.srcs/sources_1/ip/*/*.prj",
        "**/bd/**/ui/",
        "",
        "# 交付二进制默认不入库（保留 Download/README.md 清单说明）",
        "*.bit",
        "*.bin",
        "*.ltx",
        "*.mmi",
        "*.pdi",
        "*.xsa",
        "*.elf",
        "",
        "# 调试原始抓包（保留 Debug/README.md 与脚本）",
        "Debug/*.vcd",
        "Debug/*.csv",
        "Debug/*.ila",
        "Debug/*.rpt",
        "Debug/*/*.vcd",
        "Debug/*/*.csv",
        "Debug/*/*.ila",
        "Debug/*/*.rpt",
    ]
    if with_vitis:
        lines.extend([
            "",
            "# Vitis 生成物（APP src/、lscript.ld、CMakeLists.txt、boot/*.bif 照常跟踪）",
            "Vitis/platform/",
            "Vitis/**/_ide/",
            "Vitis/**/.rigel_lopper/",
            "Vitis/**/build/",
            "Vitis/**/export/",
            "Vitis/**/.compile_commands/",
            "Vitis/**/compile_commands.json",
            "Vitis/**/.clangd",
            "Vitis/.vitisWorkspace.json",
        ])
    return "\n".join(lines) + "\n"


def _render_vitis_gitignore() -> str:
    return (
        "# Vitis Unified / Classic 生成物"
        "（仅保留 APP src/、lscript.ld、CMakeLists.txt、boot/*.bif）\n"
        "platform/\n"
        "**/build/\n"
        "**/export/\n"
        "**/_ide/\n"
        "**/.rigel_lopper/\n"
        "**/.compile_commands/\n"
        "**/compile_commands.json\n"
        "**/.clangd\n"
        ".vitisWorkspace.json\n"
        "*.o\n"
        "*.d\n"
        "*.log\n"
        "*.lock\n"
        "*.elf\n"
        "*.bin\n"
        "*.pdi\n"
    )


def _render_top_rtl(top_name: str, hdl_lang: str, part: str) -> str:
    if hdl_lang == "v":
        return (
            f"`timescale 1ns / 1ps\n"
            f"// Top-level module for {part}\n"
            f"module {top_name} (\n"
            f"    input  wire i_sys_clk,\n"
            f"    input  wire i_sys_rst_n,\n"
            f"    output reg  o_heartbeat\n"
            f");\n"
            f"    always @(posedge i_sys_clk or negedge i_sys_rst_n) begin\n"
            f"        if (!i_sys_rst_n)\n"
            f"            o_heartbeat <= 1'b0;\n"
            f"        else\n"
            f"            o_heartbeat <= ~o_heartbeat;\n"
            f"    end\n"
            f"endmodule\n"
        )
    return (
        f"`timescale 1ns / 1ps\n"
        f"// Top-level module for {part}\n"
        f"module {top_name} (\n"
        f"    input  logic i_sys_clk,\n"
        f"    input  logic i_sys_rst_n,\n"
        f"    output logic o_heartbeat\n"
        f");\n"
        f"    always_ff @(posedge i_sys_clk or negedge i_sys_rst_n) begin\n"
        f"        if (!i_sys_rst_n)\n"
        f"            o_heartbeat <= 1'b0;\n"
        f"        else\n"
        f"            o_heartbeat <= ~o_heartbeat;\n"
        f"    end\n"
        f"endmodule\n"
    )


def _render_top_tb(top_name: str) -> str:
    tb_name = f"tb_{top_name.lower()}"
    return (
        f"`timescale 1ns / 1ps\n"
        f"module {tb_name};\n"
        f"    logic clk = 1'b0;\n"
        f"    logic rst_n = 1'b0;\n"
        f"    logic heartbeat;\n\n"
        f"    always #5 clk = ~clk;\n\n"
        f"    {top_name} u_dut (\n"
        f"        .i_sys_clk   (clk),\n"
        f"        .i_sys_rst_n (rst_n),\n"
        f"        .o_heartbeat (heartbeat)\n"
        f"    );\n\n"
        f"    initial begin\n"
        f"        #40 rst_n = 1'b1;\n"
        f"        #200 $finish;\n"
        f"    end\n"
        f"endmodule\n"
    )


def _render_pins_xdc(top_name: str, part: str) -> str:
    return (
        f"# Pin & I/O constraints for {top_name} ({part})\n"
        f"# 按接口/功能拆分更多 XDC 到本目录（例如 *_TIMING.xdc、*_CDC.xdc、*_BOOT.xdc）。\n"
    )


def _render_create_project_tcl(
    project_name: str, part: str, top_name: str, *, sim_top: str
) -> str:
    return (
        "# 统一原生 Vivado 工程创建脚本（GUI Tcl Console 与无头 Batch 共用，产出同构 .xpr）\n"
        "# 安全保树：Vivado create_project 遇已有 <PRJ>.srcs 不带 -force 报 [Common 17-53]，\n"
        "# 带 -force 会静默清空 .srcs；因此本脚本先同盘原子暂存 .srcs，建完 .xpr 立即还原。\n"
        "# 默认保护已有 .xpr 不被覆盖；确需在保留 .srcs 前提下重建 .xpr 时传 -tclargs -force。\n"
        "set _force 0\n"
        "if {[info exists ::argv]} {\n"
        '    foreach _a $::argv { if {$_a eq "-force"} { set _force 1 } }\n'
        "}\n"
        "set _script_dir [file dirname [file normalize [info script]]]\n"
        "set _proj_root  [file dirname [file dirname $_script_dir]]\n"
        f'set _proj_name  "{project_name}"\n'
        f'set _part       "{part}"\n'
        f'set _top        "{top_name}"\n'
        f'set _sim_top    "{sim_top}"\n'
        'set _xpr_path   [file join $_proj_root "${_proj_name}.xpr"]\n'
        'set _srcs_dir   [file join $_proj_root "${_proj_name}.srcs"]\n'
        "\n"
        'set _stale_stash [glob -nocomplain -directory $_proj_root '
        '".${_proj_name}.srcs.vmcp_preserve_*"]\n'
        "if {[llength $_stale_stash] > 0} {\n"
        '    error "VMCP_INIT_ERR: 检测到未恢复的源码暂存目录（$_stale_stash），'
        '请先还原为 ${_proj_name}.srcs。"\n'
        "}\n"
        "if {[file isfile $_xpr_path] && !$_force} {\n"
        '    error "VMCP_INIT_ERR: 工程已存在（$_xpr_path）；'
        '如需保留 .srcs 重建 .xpr 请显式传 -force。"\n'
        "}\n"
        "if {[llength [get_parts -quiet $_part]] != 1} {\n"
        '    error "VMCP_INIT_ERR: 当前 Vivado 未安装器件 $_part。"\n'
        "}\n"
        "\n"
        "proc _dir_is_empty {dir} {\n"
        "    if {[llength [glob -nocomplain -directory $dir *]] > 0} { return 0 }\n"
        "    foreach h [glob -nocomplain -types hidden -directory $dir *] {\n"
        "        set t [file tail $h]\n"
        '        if {$t ne "." && $t ne ".."} { return 0 }\n'
        "    }\n"
        "    return 1\n"
        "}\n"
        "\n"
        "proc _restore_srcs {stash target} {\n"
        '    if {$stash eq "" || ![file exists $stash]} { return }\n'
        "    if {[file exists $target]} {\n"
        "        if {[_dir_is_empty $target]} {\n"
        "            file delete -- $target\n"
        "        } else {\n"
        '            error "VMCP_INIT_ERR: 新建的 $target 非空，'
        '原始源码安全保留在 $stash，请人工合并。"\n'
        "        }\n"
        "    }\n"
        "    file rename -- $stash $target\n"
        "}\n"
        "\n"
        "proc _collect_files {root exts} {\n"
        "    set out {}\n"
        "    if {![file isdirectory $root]} { return $out }\n"
        "    foreach ext $exts {\n"
        "        foreach f [lsort [glob -nocomplain -types f -directory $root *$ext]] {\n"
        "            lappend out $f\n"
        "        }\n"
        "    }\n"
        "    foreach d [lsort [glob -nocomplain -types d -directory $root *]] {\n"
        "        set base [file tail $d]\n"
        '        if {$base in {work sim_tmp xsim.dir} || [string match "questa_*" $base] '
        '|| [string match "work_*" $base]} { continue }\n'
        "        lappend out {*}[_collect_files $d $exts]\n"
        "    }\n"
        "    return $out\n"
        "}\n"
        "\n"
        'set _srcs_stash ""\n'
        "if {[file exists $_srcs_dir]} {\n"
        '    set _srcs_stash [file join $_proj_root ".${_proj_name}.srcs.vmcp_preserve_[pid]"]\n'
        "    file rename -- $_srcs_dir $_srcs_stash\n"
        "}\n"
        'set _create_err ""\n'
        "if {[catch {\n"
        "    if {$_force} {\n"
        "        create_project $_proj_name $_proj_root -part $_part -force\n"
        "    } else {\n"
        "        create_project $_proj_name $_proj_root -part $_part\n"
        "    }\n"
        "} _create_err]} {\n"
        "    catch { _restore_srcs $_srcs_stash $_srcs_dir }\n"
        "    error $_create_err\n"
        "}\n"
        "_restore_srcs $_srcs_stash $_srcs_dir\n"
        "\n"
        "set_property target_language Verilog [current_project]\n"
        "set_property simulator_language Mixed [current_project]\n"
        "\n"
        "set _rtl_files  [_collect_files [file join $_srcs_dir sources_1 new] "
        "{.sv .v .svh .vh .mem .hex .coe}]\n"
        "set _xdc_files  [_collect_files [file join $_srcs_dir constrs_1 new] {.xdc .tcl}]\n"
        "set _sim_files  [_collect_files [file join $_srcs_dir sim_1 new] {.sv .v .svh .vh}]\n"
        "\n"
        "if {[llength $_rtl_files] > 0} {\n"
        "    add_files -norecurse -fileset sources_1 $_rtl_files\n"
        "}\n"
        "if {[llength $_xdc_files] > 0} {\n"
        "    add_files -norecurse -fileset constrs_1 $_xdc_files\n"
        "}\n"
        "if {[llength $_sim_files] > 0} {\n"
        "    add_files -norecurse -fileset sim_1 $_sim_files\n"
        "}\n"
        "\n"
        "set_property top $_top [get_filesets sources_1]\n"
        "if {[llength $_sim_files] > 0} {\n"
        "    set_property top $_sim_top [get_filesets sim_1]\n"
        "}\n"
        "update_compile_order -fileset sources_1\n"
        "update_compile_order -fileset sim_1\n"
        'puts "VMCP_INIT:xpr=[file normalize $_xpr_path]"\n'
        'puts "VMCP_INIT:top=$_top"\n'
        'puts "VMCP_INIT:part=$_part"\n'
    )


def _render_toml() -> str:
    return (
        "[layout]\n"
        'download_dir = "Download"\n'
        'debug_dir = "Debug"\n'
        'scripts_dir = "scripts"\n'
        'notes_file = "Debug/README.md"\n'
    )


def _render_download_readme(project_name: str) -> str:
    return (
        f"# {project_name} 下载交付清单\n\n"
        "日常构建在 `.runs/impl_1/` 原位覆盖；仅将需要上板、交付或留存的版本签出到本目录。\n"
        "最新有效版放本目录根，需留多份对比/保底时直接放单层子目录 `Download/<标签>/`，"
        "用完可随时清理。\n\n"
        + _DOWNLOAD_TABLE_HEADER
    )


def _render_debug_readme(project_name: str) -> str:
    return (
        f"# {project_name} 调试记录\n\n"
        "过程文件（ILA 抓包、串口日志、临时报告）按需放 `Debug/<YYYYMMDD_主题>/`，"
        "关键结论记在本页；用完的临时目录随手移入 `99_垃圾堆` 即可。\n"
    )


def _render_project_readme(
    project_name: str, part: str, top_name: str, hdl_lang: str, *, with_vitis: bool
) -> str:
    vitis_line = (
        "- `Vitis/`：原生 Vitis Workspace（`.xsa` 留存放 `Download/`，避免放空 `Vitis/` 根）\n"
        if with_vitis
        else ""
    )
    return (
        f"# {project_name}\n\n"
        f"- 器件：`{part}`\n"
        f"- 顶层：`{top_name}`（`{project_name}.srcs/sources_1/new/{top_name}.{hdl_lang}`）\n\n"
        "## 目录说明\n\n"
        f"- `{project_name}.xpr`：原生 Vivado 工程，可直接用 Vivado GUI 打开；"
        "无 `.xpr` 时在空闲 Vivado 执行 `source scripts/vivado/create_project.tcl` 重建。\n"
        f"- `{project_name}.srcs/sources_1/new/`：第一层放顶层 `{top_name}.{hdl_lang}`，"
        "子模块按功能分类存放。\n"
        f"- `{project_name}.srcs/constrs_1/new/`：按功能拆分的 XDC 约束。\n"
        f"- `{project_name}.srcs/sim_1/new/`：RTL 仿真 Testbench 源码；"
        f"仿真脚本放 `scripts/sim/`，仿真运行产物统一落入 `{project_name}.sim/`。\n"
        "- `Download/`：签出的交付固件（`.bit`/`.ltx`/`.xsa`/`BOOT.bin`）"
        "及 `Download/README.md`。\n"
        "- `Debug/`：临时上板取证与调试记录（用完随手清理）。\n"
        + vitis_line
    )


def _write_if_missing(path: Path, content: str, created: list[str], skipped: list[str]) -> None:
    if path.exists():
        skipped.append(str(path))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    created.append(str(path))


def inspect_xpr_path_drift(xpr_path: str | os.PathLike) -> dict[str, Any] | None:
    """只读检查 .xpr 首部 <Project Path=\"...\"> 是否被 Vivado 改写为绝对路径。"""
    p = Path(xpr_path)
    if not p.is_file():
        return None
    try:
        with p.open("rb") as fh:
            head = fh.read(4096).decode("utf-8-sig", errors="replace")
    except OSError:
        return None
    match = _XPR_PROJECT_PATH_RE.search(head)
    if not match:
        return None
    recorded = match.group(2).strip()
    is_abs = bool(
        re.match(r"^[A-Za-z]:[/\\]", recorded)
        or recorded.startswith("/")
        or recorded.startswith("\\\\")
    )
    if not is_abs:
        return None
    return {
        "xpr": str(p),
        "recorded_path": recorded,
        "expected_path": p.name,
    }


def normalize_xpr_project_path(
    xpr_path: str | os.PathLike, *, check_only: bool = False
) -> dict[str, Any]:
    """将 .xpr 顶行被 Vivado 改写的绝对 Path=\"E:/.../foo.xpr\" 还原为相对 Path=\"foo.xpr\"。"""
    p = Path(xpr_path).expanduser().resolve()
    if not p.is_file() or p.suffix.lower() != ".xpr":
        raise LayoutError(f"无效的 .xpr 文件：{p}")
    raw_bytes = p.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    text = raw_bytes.decode("utf-8-sig")
    match = _XPR_PROJECT_PATH_RE.search(text[:8192])
    if not match:
        return {
            "xpr": str(p),
            "drifted": False,
            "changed": False,
            "before": None,
            "after": None,
        }
    recorded = match.group(2)
    is_abs = bool(
        re.match(r"^[A-Za-z]:[/\\]", recorded)
        or recorded.startswith("/")
        or recorded.startswith("\\\\")
    )
    if not is_abs:
        return {
            "xpr": str(p),
            "drifted": False,
            "changed": False,
            "before": recorded,
            "after": recorded,
        }
    if check_only:
        return {
            "xpr": str(p),
            "drifted": True,
            "changed": False,
            "before": recorded,
            "after": p.name,
        }
    replaced = (
        text[: match.start(2)]
        + p.name
        + text[match.end(2) :]
    )
    encoded = (b"\xef\xbb\xbf" if has_bom else b"") + replaced.encode("utf-8")
    p.write_bytes(encoded)
    return {
        "xpr": str(p),
        "drifted": True,
        "changed": True,
        "before": recorded,
        "after": p.name,
    }


def scaffold_vivado_project(
    project_dir: str | os.PathLike,
    *,
    part: str,
    project_name: str = "",
    top_name: str = "",
    hdl_lang: str = "sv",
    with_vitis: bool = False,
    allow_existing_dir: bool = False,
    create_xpr: bool = False,
    vivado_path: str = "",
    timeout_seconds: int = 300,
) -> dict[str, Any]:
    """创建符合统一规范的 Vivado 原生工程骨架（可选立即无头生成 GUI 可直开的 .xpr）。"""
    part_clean = str(part or "").strip()
    if not part_clean:
        raise ValueError(
            "必须提供明确的器件型号 part（如 xc7k325tifbg676-2L 或 xczu7ev-ffvc1156-2-i）。"
        )
    lang = str(hdl_lang or "sv").strip().lower()
    if lang not in {"sv", "v"}:
        raise ValueError("hdl_lang 仅支持 'sv' 或 'v'。")

    root = Path(os.path.normpath(os.path.abspath(Path(project_dir).expanduser())))
    proj_name = validate_project_name(project_name or root.name)
    top = (
        validate_project_name(top_name)
        if top_name.strip()
        else derive_top_name(proj_name, part_clean)
    )
    sim_top = f"tb_{top.lower()}"
    xpr_path = root / f"{proj_name}.xpr"

    if xpr_path.exists():
        raise FileExistsError(f"目标工程已存在，拒绝覆盖：{xpr_path}")
    if root.exists() and not root.is_dir():
        raise ValueError(f"目标路径不是目录：{root}")
    if root.exists() and any(root.iterdir()) and not allow_existing_dir:
        raise FileExistsError(
            f"目标目录非空（{root}）；如需在已有目录补齐骨架请显式传 allow_existing_dir=true。"
        )

    created: list[str] = []
    skipped: list[str] = []
    warnings = check_path_warnings(root)

    srcs = root / f"{proj_name}.srcs"
    for d in (
        srcs / "sources_1" / "new",
        srcs / "constrs_1" / "new",
        srcs / "sim_1" / "new",
        root / "scripts" / "vivado",
        root / "scripts" / "sim",
        root / "Download",
        root / "Debug",
    ):
        d.mkdir(parents=True, exist_ok=True)
    if with_vitis:
        (root / "Vitis").mkdir(parents=True, exist_ok=True)

    prefix = re.sub(r"_TOP$", "", top, flags=re.IGNORECASE)
    top_file = srcs / "sources_1" / "new" / f"{top}.{lang}"
    xdc_file = srcs / "constrs_1" / "new" / f"{prefix}_PINS.xdc"
    tb_file = srcs / "sim_1" / "new" / f"{sim_top}.sv"
    tcl_file = root / "scripts" / "vivado" / "create_project.tcl"

    _write_if_missing(top_file, _render_top_rtl(top, lang, part_clean), created, skipped)
    _write_if_missing(xdc_file, _render_pins_xdc(top, part_clean), created, skipped)
    _write_if_missing(tb_file, _render_top_tb(top), created, skipped)
    _write_if_missing(
        tcl_file,
        _render_create_project_tcl(proj_name, part_clean, top, sim_top=sim_top),
        created,
        skipped,
    )
    _write_if_missing(
        root / ".gitignore", _render_gitignore(with_vitis=with_vitis), created, skipped
    )
    _write_if_missing(root / CONFIG_NAME, _render_toml(), created, skipped)
    _write_if_missing(
        root / "Download" / "README.md", _render_download_readme(proj_name), created, skipped
    )
    _write_if_missing(
        root / "Debug" / "README.md", _render_debug_readme(proj_name), created, skipped
    )
    _write_if_missing(
        root / "README.md",
        _render_project_readme(proj_name, part_clean, top, lang, with_vitis=with_vitis),
        created,
        skipped,
    )
    if with_vitis:
        _write_if_missing(
            root / "Vitis" / ".gitignore", _render_vitis_gitignore(), created, skipped
        )

    xpr_created = False
    xpr_normalized: dict[str, Any] | None = None
    vivado_used: str | None = None

    if create_xpr:
        from vivado_mcp.local_batch import run_local_batch

        vivado_cwd = default_vivado_cwd()
        vivado_cwd.mkdir(parents=True, exist_ok=True)
        run_log = vivado_cwd / f"init_{proj_name}.log"
        rc = run_local_batch(
            tcl=tcl_file,
            workspace=vivado_cwd,
            log=run_log,
            vivado_path=vivado_path or None,
        )
        if rc != 0 or not xpr_path.is_file():
            raise RuntimeError(
                f"Vivado 创建 .xpr 失败（rc={rc}），请查看日志：{run_log}"
            )
        xpr_created = True
        vivado_used = vivado_path or "auto"
        xpr_normalized = normalize_xpr_project_path(xpr_path, check_only=False)

    return {
        "project_root": str(root),
        "project_name": proj_name,
        "part": part_clean,
        "top_name": top,
        "top_file": str(top_file),
        "create_tcl": str(tcl_file),
        "xpr": str(xpr_path) if xpr_path.is_file() else None,
        "xpr_created": xpr_created,
        "xpr_normalized": xpr_normalized,
        "vivado_used": vivado_used,
        "with_vitis": with_vitis,
        "created_files": created,
        "skipped_existing": skipped,
        "warnings": warnings,
        "next_step": (
            f"直接用 Vivado GUI 打开 {xpr_path}"
            if xpr_created
            else f"在空闲 Vivado GUI Tcl Console 或批处理执行：source {{{tcl_file.as_posix()}}}"
        ),
    }


def _git_short_head(start: Path) -> str:
    try:
        extra: dict[str, Any] = {}
        if os.name == "nt":
            extra["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
            **extra,
        )
        if res.returncode != 0:
            return "-"
        sha = res.stdout.strip()
        if not sha:
            return "-"
        dirty = subprocess.run(
            ["git", "-C", str(start), "status", "--porcelain", "--", str(start)],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
            **extra,
        )
        return f"`{sha}-dirty`" if (dirty.returncode == 0 and dirty.stdout.strip()) else f"`{sha}`"
    except Exception:
        return "-"


def _summarize_impl_metrics(impl_dir: Path) -> str:
    if not impl_dir.is_dir():
        return "-"
    try:
        from vivado_mcp.remote_build.report_summary import summarize_directory

        summary = summarize_directory(impl_dir)
    except Exception:
        return "-"
    parts: list[str] = []
    timing = summary.get("timing") or {}
    wns = timing.get("wns_ns")
    if wns is not None:
        parts.append(f"WNS {wns:+.3f}ns")
    util = summary.get("utilization") or {}
    lut = util.get("lut_pct")
    if lut is not None:
        parts.append(f"LUT {lut:.1f}%")
    bram = util.get("bram_pct")
    if bram is not None:
        parts.append(f"BRAM {bram:.1f}%")
    dsp = util.get("dsp_pct")
    if dsp is not None:
        parts.append(f"DSP {dsp:.1f}%")
    return ", ".join(parts) if parts else "-"


def _discover_run_artifacts(project_root: Path, xpr: Path | None, run_name: str) -> list[Path]:
    stem = xpr.stem if xpr else project_root.name
    impl_dir = project_root / f"{stem}.runs" / run_name
    if not impl_dir.is_dir():
        return []
    found: list[Path] = []
    for suffix in _DEFAULT_ARTIFACT_SUFFIXES:
        matches = sorted(
            (p for p in impl_dir.iterdir() if p.is_file() and p.suffix.lower() == suffix),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if matches:
            found.append(matches[0])
    return found


def _upsert_download_manifest(
    readme_path: Path, project_name: str, rows: list[dict[str, Any]]
) -> None:
    if readme_path.is_file():
        text = readme_path.read_text(encoding="utf-8-sig", errors="replace")
    else:
        text = _render_download_readme(project_name)

    lines = text.splitlines()
    header_idx = -1
    for i, line in enumerate(lines):
        if line.strip().startswith("| 文件 ") and "SHA-256" in line:
            header_idx = i
            break

    if header_idx == -1:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(_DOWNLOAD_TABLE_HEADER.splitlines())
        header_idx = len(lines) - 2

    # 定位表格末尾
    table_start = header_idx + 2
    table_end = table_start
    while table_end < len(lines) and lines[table_end].lstrip().startswith("|"):
        table_end += 1

    existing_rows = lines[table_start:table_end]

    def _fmt_row(item: dict[str, Any]) -> str:
        rel = item["rel_path"]
        link = f"[{rel}]({rel})"
        label = item["label"] or "current"
        size_str = f"{item['bytes']:,}"
        sha_short = f"`{item['sha256'][:16]}`"
        git_col = item["git"]
        metrics = item["metrics"]
        note = item["note"].replace("|", "/").replace("\n", " ").strip() or "-"
        return f"| {link} | {label} | {size_str} | {sha_short} | {git_col} | {metrics} | {note} |"

    for item in rows:
        target_link = f"[{item['rel_path']}]("
        rendered = _fmt_row(item)
        replaced = False
        for idx, line in enumerate(existing_rows):
            if target_link in line:
                existing_rows[idx] = rendered
                replaced = True
                break
        if not replaced:
            existing_rows.append(rendered)

    updated = lines[:table_start] + existing_rows + lines[table_end:]
    readme_path.write_text("\n".join(updated).rstrip() + "\n", encoding="utf-8")


def _upsert_sha256_manifest(sha_path: Path, promoted: list[dict[str, Any]]) -> None:
    """按标准 GNU sha256sum 格式增量更新 manifest.sha256，保留无关条目。"""
    entries: dict[str, str] = {}
    order: list[str] = []
    if sha_path.is_file():
        for raw_line in sha_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) == 2 and len(parts[0]) == 64:
                rel = parts[1].strip().lstrip("*")
                if rel not in entries:
                    order.append(rel)
                entries[rel] = parts[0].lower()
    for item in promoted:
        rel = str(item["rel_path"]).replace("\\", "/")
        if rel not in entries:
            order.append(rel)
        entries[rel] = str(item["sha256"]).lower()
    lines = [f"{entries[rel]}  {rel}" for rel in order]
    sha_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")


def promote_artifacts(
    project: str | os.PathLike,
    *,
    files: list[str] | None = None,
    label: str = "",
    note: str = "",
    overwrite: bool | None = None,
    update_manifest: bool = True,
    write_sha256_manifest: bool | None = None,
    run_name: str = "impl_1",
    normalize_xpr: bool = False,
) -> dict[str, Any]:
    """将指定或 .runs/impl_1 的交付产物签出到 Download/（或平铺 Download/<label>/）并更新清单。"""
    layout = resolve_layout(project)
    root = layout.project_root
    download_dir = layout.download_dir
    clean_label = str(label or "").strip()
    if clean_label:
        if not _SAFE_LABEL_RE.fullmatch(clean_label):
            raise ValueError(
                f"标签名 {clean_label!r} 仅允许字母/数字/点/下划线/连字符，"
                "且必须为单层目录名（不套子目录）。"
            )
        target_dir = download_dir / clean_label
        allow_overwrite = False if overwrite is None else bool(overwrite)
    else:
        target_dir = download_dir
        allow_overwrite = True if overwrite is None else bool(overwrite)

    sources: list[Path] = []
    if files:
        for raw in files:
            p = Path(raw).expanduser()
            if not p.is_absolute():
                p = (root / p).resolve()
            else:
                p = p.resolve()
            if not p.is_file():
                raise FileNotFoundError(f"待签出产物不存在：{p}")
            sources.append(p)
    else:
        sources = _discover_run_artifacts(root, layout.xpr, run_name)
        if not sources:
            raise FileNotFoundError(
                f"未在 {run_name} 中自动发现 .bit/.ltx/.mmi/.xsa 产物，请显式传入 files 列表。"
            )

    if clean_label and target_dir.exists() and not allow_overwrite:
        raise FileExistsError(
            f"目标留档目录已存在（{target_dir}）；如需覆盖请显式传 overwrite=true，或换一个 label。"
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    stem = layout.xpr.stem if layout.xpr else root.name
    impl_dir = root / f"{stem}.runs" / run_name
    git_rev = _git_short_head(root)
    metrics = _summarize_impl_metrics(impl_dir)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    effective_note = note.strip() or f"签出于 {stamp}"

    promoted: list[dict[str, Any]] = []
    for src in sources:
        dst = target_dir / src.name
        if dst.exists() and not allow_overwrite:
            raise FileExistsError(f"目标文件已存在（{dst}），请设置 overwrite=true。")
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)
        rel_path = dst.relative_to(download_dir).as_posix()
        promoted.append({
            "source": str(src),
            "destination": str(dst),
            "rel_path": rel_path,
            "label": clean_label or "current",
            "bytes": dst.stat().st_size,
            "sha256": _sha256_file(dst),
            "git": git_rev,
            "metrics": metrics,
            "note": effective_note,
        })

    manifest_path = download_dir / "README.md"
    if update_manifest:
        _upsert_download_manifest(manifest_path, stem, promoted)

    sha_manifest_path = download_dir / "manifest.sha256"
    should_write_sha = (
        bool(write_sha256_manifest)
        if write_sha256_manifest is not None
        else sha_manifest_path.is_file()
    )
    if should_write_sha:
        _upsert_sha256_manifest(sha_manifest_path, promoted)

    xpr_norm = None
    if normalize_xpr and layout.xpr is not None:
        xpr_norm = normalize_xpr_project_path(layout.xpr, check_only=False)

    return {
        "project_root": str(root),
        "download_dir": str(download_dir),
        "target_dir": str(target_dir),
        "label": clean_label or "current",
        "manifest": str(manifest_path) if update_manifest else None,
        "sha256_manifest": str(sha_manifest_path) if should_write_sha else None,
        "promoted": promoted,
        "xpr_normalized": xpr_norm,
    }

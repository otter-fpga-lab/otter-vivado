"""VIV-2: 可复用的 .xpr 工程构建流程（生成 Tcl，供 run_batch_tcl / run-batch 托管执行）。

流程：open_project → 增量 DCP 管理 → 按 ``start`` 只重跑必要阶段 → 实现到 ``to_step``
→ 可选多线程布线 + Windows ``0xC0000374`` 单步断点自动回退 → 输出 bit 路径/WNS → 可选导出 XSA。

``start``:
  - ``auto``  综合过期或未完成才重跑综合，否则只跑实现（不强制全编）。
  - ``synth`` 强制重跑综合 + 实现。
  - ``impl``  只跑实现（典型：只改 XDC）；综合若被标记过期则 Force Up-to-Date
              （``set_property NEEDS_REFRESH false``），要求已有综合 DCP。

``incremental``:
  - ``keep``  保持工程现有增量设置（缺文件时显式发出 CRITICAL WARNING，默认兼容旧行为）。
  - ``auto``  在 ``reset_run`` 清空 ``impl_1`` 之前，自动将现有 routed DCP 快照到
              用户缓存目录（绝不污染工程目录/Git）并启用增量实现；收敛后自动刷新快照。
  - ``off``   本次运行临时关闭增量参考（用于干净签核），运行后还原属性。
  - ``<dcp>`` 使用指定的显式 ``.dcp`` 路径作为增量参考。

``route_mode``:
  - ``safe``           默认安全模式，尊重工程原有 ``TCL.PRE/POST`` 钩子（如单线程布线钩子）。
  - ``fast_fallback``  先以 ``route_threads`` 多线程试跑 ``route_design``；若子进程因
                       ``0xC0000374`` / 异常崩溃退出（非真实设计 ERROR），自动
                       ``reset_run -prev_step`` 切单线程仅补跑 ``route_design``，
                       不重跑综合与布局，并在任何退出路径无条件还原工程钩子属性。
  - ``fast_bit_first`` 极速调试流：先跑项目模式到 ``phys_opt_design``（完整多线程），再打开
                       ``physopt/placed`` DCP 多线程布线并**先写 .bit/.ltx 和报告，最后写 .dcp**，
                       规避 ``write_checkpoint`` 阶段 ``0xC0000374`` 导致前面全白跑。
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from vivado_mcp.project_layout import user_cache_root
from vivado_mcp.vivado.tcl_utils import validate_identifier

XPR_BUILD_STARTS = ("auto", "synth", "impl")
XPR_BUILD_TO_STEPS = ("synth", "route_design", "write_bitstream")
XPR_ROUTE_MODES = ("safe", "fast_fallback", "fast_bit_first")
_SAFE_SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TCL_FORBIDDEN_VAL_RE = re.compile(r'[\r\n;$\[\]{}"\\]')


def normalize_build_kv_overrides(
    raw: dict[str, Any] | list[str] | tuple[str, ...] | None,
    *,
    label: str = "override",
    allow_bare_flag: bool = False,
) -> tuple[str, ...]:
    """将 dict 或列表形式的 generic / verilog_define 规范化为安全的 ``KEY=VAL`` 元组。"""
    if not raw:
        return ()
    items: list[str] = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            key = str(k).strip()
            if not _SAFE_KEY_RE.fullmatch(key):
                raise ValueError(f"{label} 键名非法: {k!r}")
            if v is None or v is True:
                if allow_bare_flag:
                    items.append(key)
                    continue
                val = "1"
            elif v is False:
                val = "0"
            else:
                val = str(v).strip()
            if not val or _TCL_FORBIDDEN_VAL_RE.search(val):
                raise ValueError(f"{label} 值含非法字符: {k}={v!r}")
            items.append(f"{key}={val}")
    elif isinstance(raw, (list, tuple)):
        for entry in raw:
            text = str(entry).strip()
            if not text:
                continue
            if "=" in text:
                key, val = text.split("=", 1)
                key, val = key.strip(), val.strip()
                if not _SAFE_KEY_RE.fullmatch(key):
                    raise ValueError(f"{label} 键名非法: {entry!r}")
                if not val or _TCL_FORBIDDEN_VAL_RE.search(val):
                    raise ValueError(f"{label} 值含非法字符: {entry!r}")
                items.append(f"{key}={val}")
            elif allow_bare_flag and _SAFE_KEY_RE.fullmatch(text):
                items.append(text)
            else:
                raise ValueError(f"{label} 条目格式应为 KEY=VAL: {entry!r}")
    else:
        raise ValueError(f"{label} 必须是 dict 或字符串列表")
    return tuple(items)


def validate_artifact_suffix(suffix: str | None) -> str:
    """校验可选产物变体后缀（如 lite_m3），拒绝路径分隔符或 Tcl 元字符。"""
    clean = str(suffix or "").strip()
    if not clean:
        return ""
    if not _SAFE_SUFFIX_RE.fullmatch(clean) or ".." in clean:
        raise ValueError(f"artifact_suffix 仅允许字母/数字/点/下划线/连字符: {suffix!r}")
    return clean


def _tcl_path(p: Path | str) -> str:
    text = str(p).replace("\\", "/")
    if any(ch in text for ch in "{}"):
        raise ValueError(f"路径不能包含花括号: {text}")
    return "{" + text + "}"


def _project_cache_key(xpr_path: Path) -> str:
    norm = str(xpr_path.resolve()).replace("\\", "/").lower()
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]
    safe_stem = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in xpr_path.stem)[:24]
    return f"{safe_stem or 'proj'}_{digest}"


def find_project_routed_dcp(xpr_path: Path | str, *, impl_run: str = "impl_1") -> Path | None:
    """查找工程最近一次产生的 routed DCP（优先 postroute_physopt，其次 routed）。"""
    xp = Path(xpr_path).expanduser().resolve()
    impl_dir = xp.parent / f"{xp.stem}.runs" / impl_run
    if not impl_dir.is_dir():
        return None
    for pat in ("*_postroute_physopt.dcp", "*_routed.dcp"):
        hits = sorted(
            (p for p in impl_dir.glob(pat) if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if hits:
            return hits[0]
    return None


def _ensure_route_hook_scripts(
    hook_dir: Path, *, route_threads: int
) -> tuple[Path, Path]:
    """在用户缓存目录生成无污染的临时 route pre 钩子脚本（多线程试跑 + 单线程回退）。"""
    hook_dir.mkdir(parents=True, exist_ok=True)
    fast_pre = hook_dir / f"otter_fast_route_pre_{route_threads}t.tcl"
    safe_pre = hook_dir / "otter_safe_route_pre_1t.tcl"
    fast_body = (
        f"# Auto-generated by otter-vivado fast_fallback (threads={route_threads})\n"
        f"set ::_otter_saved_route_threads [get_param general.maxThreads]\n"
        f"set_param general.maxThreads {route_threads}\n"
        f'puts "OTTER_ROUTE_PRE: general.maxThreads=[get_param general.maxThreads] '
        f'(saved=$::_otter_saved_route_threads)"\n'
    )
    safe_body = (
        "# Auto-generated by otter-vivado single-thread fallback (0xC0000374 guard)\n"
        "set ::_otter_saved_route_threads [get_param general.maxThreads]\n"
        "if {$::_otter_saved_route_threads > 1} {set_param general.maxThreads 1}\n"
        'puts "OTTER_ROUTE_PRE: general.maxThreads=[get_param general.maxThreads] '
        '(saved=$::_otter_saved_route_threads, fallback=1)"\n'
    )
    if not fast_pre.is_file() or fast_pre.read_text(encoding="utf-8") != fast_body:
        fast_pre.write_text(fast_body, encoding="utf-8", newline="\n")
    if not safe_pre.is_file() or safe_pre.read_text(encoding="utf-8") != safe_body:
        safe_pre.write_text(safe_body, encoding="utf-8", newline="\n")
    return fast_pre.resolve(), safe_pre.resolve()


def _emit_incr_setup_tcl(
    lines: list[str],
    *,
    incremental: str,
    ref_cache_dcp: Path,
) -> tuple[bool, bool]:
    """生成增量 DCP 管理 Tcl，返回 ``(need_restore_incr, auto_refresh_snapshot)``。"""
    mode = incremental.strip()
    low = mode.lower()
    if low == "keep":
        lines += [
            "# 增量 DCP 检查：属性已设但文件缺失时显式告警（Vivado 只给一条易被忽略的 CW）",
            "foreach r [list $S $I] {",
            '  if {![catch {get_property INCREMENTAL_CHECKPOINT $r} inc] && $inc ne ""'
            " && ![file exists $inc]} {",
            '    puts "CRITICAL WARNING: \\[OTTER 1-19\\] [get_property NAME $r] incremental'
            ' checkpoint missing: $inc (将按非增量运行)"',
            "  }",
            "}",
        ]
        return False, False

    lines += [
        'set otter_orig_incr ""',
        "catch {set otter_orig_incr [get_property INCREMENTAL_CHECKPOINT $I]}",
        'set otter_orig_auto_incr ""',
        "catch {set otter_orig_auto_incr [get_property AUTO_INCREMENTAL_CHECKPOINT $I]}",
    ]
    if low == "off":
        lines += [
            "catch {set_property AUTO_INCREMENTAL_CHECKPOINT 0 $I}",
            'catch {set_property INCREMENTAL_CHECKPOINT "" $I}',
            'puts "OTTER_FLOW: incremental=off (clean build)"',
        ]
        return True, False

    if low == "auto":
        ref_expr = _tcl_path(ref_cache_dcp)
        lines += [
            f"set otter_ref_dcp {ref_expr}",
            'set otter_impl_dir [get_property DIRECTORY $I]',
            'set otter_top_cur [get_property top [current_fileset]]',
            "# reset_run 会清空 impl 目录：先将现存 routed DCP 快照到用户缓存，避免 Project 1-19",
            'set otter_prev_routed ""',
            'foreach cand [list '
            '[file join $otter_impl_dir "${otter_top_cur}_postroute_physopt.dcp"] '
            '[file join $otter_impl_dir "${otter_top_cur}_routed.dcp"]] {',
            '  if {[file exists $cand]} {set otter_prev_routed $cand; break}',
            "}",
            'if {$otter_orig_incr ne "" && [file exists $otter_orig_incr]'
            ' && [string first [file normalize $otter_impl_dir]'
            ' [file normalize $otter_orig_incr]] != 0} {',
            '  puts "OTTER_FLOW: incremental=existing ($otter_orig_incr)"',
            "} else {",
            '  if {$otter_prev_routed ne ""} {',
            "    file mkdir [file dirname $otter_ref_dcp]",
            "    catch {file copy -force $otter_prev_routed $otter_ref_dcp}",
            "  }",
            '  if {[file exists $otter_ref_dcp]} {',
            "    catch {set_property AUTO_INCREMENTAL_CHECKPOINT 0 $I}",
            "    catch {set_property INCREMENTAL_CHECKPOINT $otter_ref_dcp $I}",
            '    puts "OTTER_FLOW: incremental=auto ($otter_ref_dcp)"',
            "  } else {",
            "    catch {set_property AUTO_INCREMENTAL_CHECKPOINT 0 $I}",
            '    catch {set_property INCREMENTAL_CHECKPOINT "" $I}',
            '    puts "OTTER_FLOW: incremental=auto (no prior routed DCP, clean baseline)"',
            "  }",
            "}",
        ]
        return True, True

    # 显式 DCP 路径
    dcp = Path(mode.strip('"')).expanduser().resolve()
    if not dcp.is_file():
        raise FileNotFoundError(f"指定的增量参考 DCP 不存在: {dcp}")
    if not str(dcp).isascii():
        raise ValueError(f"增量参考 DCP 路径含非 ASCII 字符: {dcp}")
    lines += [
        "catch {set_property AUTO_INCREMENTAL_CHECKPOINT 0 $I}",
        f"set_property INCREMENTAL_CHECKPOINT {_tcl_path(dcp)} $I",
        f'puts "OTTER_FLOW: incremental=explicit ({dcp.as_posix()})"',
    ]
    return True, False


def build_fast_bit_first_resume_tcl(
    xpr: str | Path,
    *,
    impl_run: str = "impl_1",
    to_step: str = "write_bitstream",
    export_xsa: bool = False,
    xsa_path: str | Path | None = None,
) -> str:
    """生成单线程断点续跑脚本：fast_bit_first 发生 0xC0000374 时从 physopt.dcp 恢复。"""
    xpath = Path(str(xpr).strip().strip('"')).expanduser().resolve()
    impl = validate_identifier(impl_run, "impl_run")
    lines = [
        "# Generated by otter-vivado 0xC0000374 single-thread resume (skip synth/place).",
        f"open_project {_tcl_path(xpath)}",
        f"set I [get_runs {impl}]",
        "set impl_dir [get_property DIRECTORY $I]",
        "set top [get_property top [current_fileset]]",
        'set resume_dcp ""',
        'foreach cand [list '
        '[file join $impl_dir "${top}_physopt.dcp"] '
        '[file join $impl_dir "${top}_placed.dcp"]] {',
        '  if {[file exists $cand]} {set resume_dcp $cand; break}',
        "}",
        'if {$resume_dcp eq ""} {'
        'puts "ERROR: \\[OTTER 1-2\\] 找不到可续跑的 physopt/placed DCP"; exit 1}',
        'puts "OTTER_FLOW: resume_from_dcp=$resume_dcp (single-thread 0xC0000374 fallback)"',
        "close_project",
        "open_checkpoint $resume_dcp",
        "set_param general.maxThreads 1",
        "route_design",
        "set_param general.maxThreads 8",
        'report_timing_summary -delay_type min_max -max_paths 10'
        ' -file [file join $impl_dir "${top}_timing_summary_routed.rpt"]',
        'report_utilization -file [file join $impl_dir "${top}_utilization_placed.rpt"]',
        'write_checkpoint -force [file join $impl_dir "${top}_routed.dcp"]',
    ]
    if to_step == "write_bitstream":
        lines += [
            'set bit [file join $impl_dir "${top}.bit"]',
            "write_bitstream -force $bit",
            'catch {write_debug_probes -quiet -force [file join $impl_dir "${top}.ltx"]}',
            'set mmi [file join $impl_dir "${top}.mmi"]',
            "catch {write_mem_info -force $mmi}",
            'if {[file exists $bit]} {puts "OTTER_FLOW: bit=$bit"}',
            'if {[file exists $mmi]} {puts "OTTER_FLOW: mmi=$mmi"}',
        ]
    if export_xsa:
        xsa_expr = (
            _tcl_path(Path(str(xsa_path)).expanduser().resolve())
            if xsa_path
            else f"[file join {_tcl_path(xpath.parent)} ${{top}}.xsa]"
        )
        include_bit = " -include_bit" if to_step == "write_bitstream" else ""
        lines += [
            f"set xsa {xsa_expr}",
            f"write_hw_platform -fixed{include_bit} -force -file $xsa",
            'puts "OTTER_FLOW: xsa=$xsa"',
        ]
    lines += ["close_design", "exit 0", ""]
    return "\n".join(lines)


def build_xpr_build_tcl(
    xpr: str | Path,
    *,
    start: str = "auto",
    to_step: str = "write_bitstream",
    export_xsa: bool = False,
    xsa_path: str | Path | None = None,
    jobs: int | None = None,
    synth_run: str = "synth_1",
    impl_run: str = "impl_1",
    incremental: str = "keep",
    route_mode: str = "safe",
    route_threads: int = 4,
    incr_cache_dir: Path | None = None,
    generics: dict[str, Any] | list[str] | tuple[str, ...] | None = None,
    verilog_defines: dict[str, Any] | list[str] | tuple[str, ...] | None = None,
    artifact_suffix: str = "",
    export_mmi: bool = True,
) -> str:
    """生成 xpr_build 流程 Tcl（只校验参数与 .xpr 存在，不启动 Vivado）。"""
    xpath = Path(str(xpr).strip().strip('"')).expanduser()
    if xpath.suffix.lower() != ".xpr":
        raise ValueError(f"xpr_build 需要 .xpr 工程文件: {xpath}")
    if not xpath.is_file():
        raise FileNotFoundError(f".xpr 文件不存在: {xpath}")
    resolved_xpr = xpath.resolve()
    if not str(resolved_xpr).isascii():
        raise ValueError(f".xpr 路径含非 ASCII 字符，Vivado batch 不可靠: {xpath}")
    eff_start = (start or "auto").strip().lower()
    if eff_start not in XPR_BUILD_STARTS:
        raise ValueError(f"start 只能是 {'/'.join(XPR_BUILD_STARTS)}（收到 {start!r}）")
    eff_to = (to_step or "write_bitstream").strip().lower()
    if eff_to in {"bit", "bitstream"}:
        eff_to = "write_bitstream"
    if eff_to not in XPR_BUILD_TO_STEPS:
        raise ValueError(f"to_step 只能是 {'/'.join(XPR_BUILD_TO_STEPS)}（收到 {to_step!r}）")
    if eff_start == "impl" and eff_to == "synth":
        raise ValueError("start=impl 与 to_step=synth 矛盾")
    eff_route_mode = (route_mode or "safe").strip().lower()
    if eff_route_mode not in XPR_ROUTE_MODES:
        raise ValueError(
            f"route_mode 只能是 {'/'.join(XPR_ROUTE_MODES)}（收到 {route_mode!r}）"
        )
    eff_route_threads = max(1, min(int(route_threads or 4), 8))
    synth = validate_identifier(synth_run, "synth_run")
    impl = validate_identifier(impl_run, "impl_run")
    eff_jobs = int(jobs) if jobs else max(1, min(8, os.cpu_count() or 4))
    eff_jobs = max(1, min(eff_jobs, 64))
    norm_generics = normalize_build_kv_overrides(generics, label="generics", allow_bare_flag=False)
    norm_defines = normalize_build_kv_overrides(
        verilog_defines, label="verilog_defines", allow_bare_flag=True
    )
    eff_suffix = validate_artifact_suffix(artifact_suffix)
    has_variant_overrides = bool(norm_generics or norm_defines)

    cache_root = incr_cache_dir or (user_cache_root() / "incr_refs")
    proj_key = _project_cache_key(resolved_xpr)
    ref_cache_dcp = (cache_root / proj_key / "routed_ref.dcp").resolve()
    if not str(ref_cache_dcp).isascii():
        raise ValueError(f"增量缓存路径含非 ASCII 字符: {ref_cache_dcp}")

    lines: list[str] = [
        "# Generated by otter-vivado xpr_build (VIV-2). Do not hand-edit; regenerate instead.",
        f"open_project {_tcl_path(resolved_xpr)}",
        f"set S [get_runs {synth}]",
        f"set I [get_runs {impl}]",
        "proc otter_ok {r} {set s [get_property STATUS $r];"
        " expr {[string match -nocase {*complete*} $s]"
        " && ![string match -nocase {*error*} $s]}}",
        'proc otter_fail {msg} {puts "ERROR: \\[OTTER 1-1\\] $msg"; exit 1}',
    ]
    if has_variant_overrides:
        lines += [
            'set otter_orig_generic ""',
            'set otter_orig_define ""',
            "catch {set otter_orig_generic [get_property generic [get_filesets sources_1]]}",
            "catch {set otter_orig_define [get_property verilog_define [get_filesets sources_1]]}",
        ]
        if norm_generics:
            gen_expr = " ".join("{" + item + "}" for item in norm_generics)
            lines.append(
                f"set_property generic [concat $otter_orig_generic [list {gen_expr}]] "
                "[get_filesets sources_1]"
            )
            lines.append(f'puts "OTTER_FLOW: generics={",".join(norm_generics)}"')
        if norm_defines:
            def_expr = " ".join("{" + item + "}" for item in norm_defines)
            lines.append(
                f"set_property verilog_define [concat $otter_orig_define [list {def_expr}]] "
                "[get_filesets sources_1]"
            )
            lines.append(f'puts "OTTER_FLOW: verilog_defines={",".join(norm_defines)}"')
    restore_variant_tcl = (
        "catch {set_property generic $otter_orig_generic [get_filesets sources_1]}; "
        "catch {set_property verilog_define $otter_orig_define [get_filesets sources_1]}"
        if has_variant_overrides
        else ""
    )

    need_restore_incr = False
    auto_refresh_snapshot = False
    if eff_to != "synth":
        need_restore_incr, auto_refresh_snapshot = _emit_incr_setup_tcl(
            lines, incremental=incremental or "keep", ref_cache_dcp=ref_cache_dcp
        )
    else:
        _emit_incr_setup_tcl(lines, incremental="keep", ref_cache_dcp=ref_cache_dcp)

    lines.append("set need_synth 0")
    if eff_start == "synth" or has_variant_overrides:
        lines.append("set need_synth 1")
    elif eff_start == "auto":
        lines.append(
            "if {[get_property NEEDS_REFRESH $S] || ![otter_ok $S]} {set need_synth 1}"
        )
    else:  # impl
        lines += [
            'if {![otter_ok $S]} {otter_fail "start=impl 需要已完成的综合 run，请用 start=auto"}',
            "if {[get_property NEEDS_REFRESH $S]} {",
            '  puts "OTTER_FLOW: synth marked stale; forcing up-to-date'
            ' (仅适用于只改实现约束/XDC)"',
            "  set_property NEEDS_REFRESH false $S",
            "}",
        ]
    if eff_start != "impl":  # start=impl 不生成任何综合重跑命令
        lines += [
            "if {$need_synth} {",
            '  puts "OTTER_FLOW: synth stale/forced -> rerun synth"',
            f"  reset_run {synth}",
            f"  launch_runs {synth} -jobs {eff_jobs}",
            f"  wait_on_run {synth}",
            '  if {![otter_ok $S]} {otter_fail "synth failed: [get_property STATUS $S]"}',
            "} else {",
            '  puts "OTTER_FLOW: synth up-to-date -> skip synth"',
            "}",
        ]

    if eff_to == "synth":
        if restore_variant_tcl:
            lines.append(restore_variant_tcl)
        lines.append('puts "OTTER_FLOW: done to_step=synth"')
        lines += ["close_project", "exit 0", ""]
        return "\n".join(lines)

    force_impl = "1" if eff_start == "impl" else "0"
    restore_incr_tcl = (
        'catch {set_property INCREMENTAL_CHECKPOINT $otter_orig_incr $I}; '
        'if {$otter_orig_auto_incr ne ""} {'
        'catch {set_property AUTO_INCREMENTAL_CHECKPOINT $otter_orig_auto_incr $I}}'
        if need_restore_incr
        else ""
    )

    if eff_route_mode == "safe":
        lines += [
            "if {$need_synth || [get_property NEEDS_REFRESH $I]"
            f" || ![string match -nocase {{{eff_to}*complete*}} [get_property STATUS $I]]"
            f" || {force_impl}}} {{",
            f"  reset_run {impl}",
            f"  launch_runs {impl} -to_step {eff_to} -jobs {eff_jobs}",
            f"  wait_on_run {impl}",
            "} else {",
            '  puts "OTTER_FLOW: impl up-to-date -> skip impl"',
            "}",
        ]
        if restore_incr_tcl:
            lines.append(restore_incr_tcl)
        if restore_variant_tcl:
            lines.append(restore_variant_tcl)
        lines.append('if {![otter_ok $I]} {otter_fail "impl failed: [get_property STATUS $I]"}')
    elif eff_route_mode == "fast_fallback":
        hook_dir = (incr_cache_dir.parent if incr_cache_dir else user_cache_root()) / "flow_hooks"
        fast_pre, safe_pre = _ensure_route_hook_scripts(
            hook_dir, route_threads=eff_route_threads
        )
        lines += [
            "# Windows 多线程布线 + 0xC0000374 断点自动单线程回退（退出前必还原原工程钩子）",
            'proc otter_is_route_crash {impl_run_obj} {',
            "  set d [get_property DIRECTORY $impl_run_obj]",
            "  set has_prev 0",
            '  foreach f [glob -nocomplain [file join $d "*_physopt.dcp"]'
            ' [file join $d "*_placed.dcp"]] {set has_prev 1; break}',
            "  if {!$has_prev} {return 0}",
            '  set rlog [file join $d "runme.log"]',
            '  if {![file exists $rlog]} {return 1}',
            "  set fh [open $rlog r]; set txt [read $fh]; close $fh",
            '  if {[regexp -nocase {(0xC0000374|3221226356|'
            'Abnormal program termination|EXCEPTION_ACCESS_VIOLATION)} $txt]} {return 1}',
            '  if {[regexp -line {^ERROR:} $txt]} {return 0}',
            "  return 1",
            "}",
            'set otter_orig_route_pre ""',
            "catch {set otter_orig_route_pre [get_property STEPS.ROUTE_DESIGN.TCL.PRE $I]}",
            "if {$need_synth || [get_property NEEDS_REFRESH $I]"
            f" || ![string match -nocase {{{eff_to}*complete*}} [get_property STATUS $I]]"
            f" || {force_impl}}} {{",
            f'  puts "OTTER_FLOW: route_mode=fast_fallback threads={eff_route_threads}"',
            f"  set_property STEPS.ROUTE_DESIGN.TCL.PRE {_tcl_path(fast_pre)} $I",
            "  set otter_run_err [catch {",
            f"    reset_run {impl}",
            f"    launch_runs {impl} -to_step {eff_to} -jobs {eff_jobs}",
            f"    wait_on_run {impl}",
            "  } otter_run_msg]",
            "  catch {set_property STEPS.ROUTE_DESIGN.TCL.PRE $otter_orig_route_pre $I}",
            "  if {$otter_run_err || ![otter_ok $I]} {",
            "    if {[otter_is_route_crash $I]} {",
            '      puts "OTTER_FLOW: route_fallback=1 reason=route_crash_detected'
            ' -> reset_run -prev_step + single-thread retry"',
            f"      set_property STEPS.ROUTE_DESIGN.TCL.PRE {_tcl_path(safe_pre)} $I",
            "      catch {",
            f"        reset_run -prev_step {impl}",
            f"        launch_runs {impl} -to_step {eff_to} -jobs {eff_jobs}",
            f"        wait_on_run {impl}",
            "      }",
            "      catch {set_property STEPS.ROUTE_DESIGN.TCL.PRE $otter_orig_route_pre $I}",
            "    }",
            "  }",
            "} else {",
            '  puts "OTTER_FLOW: impl up-to-date -> skip impl"',
            "}",
        ]
        if restore_incr_tcl:
            lines.append(restore_incr_tcl)
        if restore_variant_tcl:
            lines.append(restore_variant_tcl)
        lines.append('if {![otter_ok $I]} {otter_fail "impl failed: [get_property STATUS $I]"}')
    else:  # fast_bit_first
        lines += [
            f'puts "OTTER_FLOW: route_mode=fast_bit_first threads={eff_route_threads}"',
            "set impl_dir [get_property DIRECTORY $I]",
            "set top [get_property top [current_fileset]]",
            'set pre_step "place_design"',
            "if {![catch {get_property STEPS.PHYS_OPT_DESIGN.IS_ENABLED $I} phys_en]"
            " && $phys_en} {",
            '  set pre_step "phys_opt_design"',
            "}",
            "if {$need_synth || [get_property NEEDS_REFRESH $I]"
            f" || ![otter_ok $I] || {force_impl}}} {{",
            f"  reset_run {impl}",
            f"  launch_runs {impl} -to_step $pre_step -jobs {eff_jobs}",
            f"  wait_on_run {impl}",
            "}",
        ]
        if restore_incr_tcl:
            lines.append(restore_incr_tcl)
        if restore_variant_tcl:
            lines.append(restore_variant_tcl)
        lines += [
            'if {![otter_ok $I]} {otter_fail "pre-route impl failed: [get_property STATUS $I]"}',
            'set start_dcp ""',
            'foreach cand [list '
            '[file join $impl_dir "${top}_physopt.dcp"] '
            '[file join $impl_dir "${top}_placed.dcp"]] {',
            '  if {[file exists $cand]} {set start_dcp $cand; break}',
            "}",
            'if {$start_dcp eq ""} {otter_fail "missing physopt/placed DCP for fast_bit_first"}',
            "close_project",
            "open_checkpoint $start_dcp",
            f"set_param general.maxThreads {eff_route_threads}",
            "route_design",
            'report_timing_summary -delay_type min_max -max_paths 10'
            ' -file [file join $impl_dir "${top}_timing_summary_routed.rpt"]',
            'report_utilization -file [file join $impl_dir "${top}_utilization_placed.rpt"]',
        ]
        if eff_to == "write_bitstream":
            lines += [
                'set bit [file join $impl_dir "${top}.bit"]',
                "write_bitstream -force $bit",
                'catch {write_debug_probes -quiet -force [file join $impl_dir "${top}.ltx"]}',
            ]
            if export_mmi:
                lines += [
                    'set mmi [file join $impl_dir "${top}.mmi"]',
                    "catch {write_mem_info -force $mmi}",
                    'if {[file exists $mmi]} {puts "OTTER_FLOW: mmi=$mmi"}',
                ]
            lines.append('if {[file exists $bit]} {puts "OTTER_FLOW: bit=$bit"}')
            if eff_suffix:
                lines += [
                    f'foreach ext {{bit ltx mmi}} {{set src [file join $impl_dir "${{top}}.$ext"]; '
                    f'if {{[file exists $src]}} {{'
                    f'file copy -force $src [file join $impl_dir "${{top}}_{eff_suffix}.$ext"]}}}}',
                ]
        if export_xsa:
            xsa_expr = (
                _tcl_path(Path(str(xsa_path)).expanduser().resolve())
                if xsa_path
                else f"[file join {_tcl_path(resolved_xpr.parent)} ${{top}}.xsa]"
            )
            include_bit = " -include_bit" if eff_to == "write_bitstream" else ""
            lines += [
                f"set xsa {xsa_expr}",
                f"write_hw_platform -fixed{include_bit} -force -file $xsa",
                'puts "OTTER_FLOW: xsa=$xsa"',
            ]
        lines += [
            "# 最后写 routed DCP，即使 0xC0000374 发生也不影响已落盘的 bit/ltx/rpt",
            'puts "OTTER_FLOW: bit_ready=1 (pre-dcp)"',
            "set_param general.maxThreads 1",
            'set routed_dcp [file join $impl_dir "${top}_routed.dcp"]',
            "catch {write_checkpoint -force $routed_dcp}",
        ]
        if auto_refresh_snapshot:
            lines += [
                'if {[file exists $routed_dcp]} {',
                f"  file mkdir {_tcl_path(ref_cache_dcp.parent)}",
                f"  catch {{file copy -force $routed_dcp {_tcl_path(ref_cache_dcp)}}}",
                "}",
            ]
        lines += ["close_design", "exit 0", ""]
        return "\n".join(lines)

    # safe / fast_fallback 共同收尾
    lines += [
        'catch {puts "OTTER_FLOW: WNS=[get_property STATS.WNS $I]'
        ' WHS=[get_property STATS.WHS $I]"}',
        "set top [get_property top [current_fileset]]",
        "set impl_dir [get_property DIRECTORY $I]",
        'set bit [file join $impl_dir ${top}.bit]',
        'if {[file exists $bit]} {puts "OTTER_FLOW: bit=$bit"}',
    ]
    if eff_to == "write_bitstream" and export_mmi:
        lines += [
            'set mmi [file join $impl_dir "${top}.mmi"]',
            "if {![file exists $mmi]} {",
            "  catch {open_run $I; write_mem_info -force $mmi; close_design}",
            "}",
            'if {[file exists $mmi]} {puts "OTTER_FLOW: mmi=$mmi"}',
        ]
    if eff_to == "write_bitstream" and eff_suffix:
        lines += [
            f'foreach ext {{bit ltx mmi}} {{set src [file join $impl_dir "${{top}}.$ext"]; '
            f'if {{[file exists $src]}} {{'
            f'file copy -force $src [file join $impl_dir "${{top}}_{eff_suffix}.$ext"]}}}}',
        ]
    if auto_refresh_snapshot:
        lines += [
            "# 收敛（WNS >= 0）时刷新用户缓存中的增量参考 DCP",
            'set otter_wns ""',
            "catch {set otter_wns [get_property STATS.WNS $I]}",
            'if {$otter_wns eq "" || ($otter_wns >= 0.0)} {',
            '  foreach cand [list '
            '[file join $impl_dir "${top}_postroute_physopt.dcp"] '
            '[file join $impl_dir "${top}_routed.dcp"]] {',
            '    if {[file exists $cand]} {',
            f"      file mkdir {_tcl_path(ref_cache_dcp.parent)}",
            f"      catch {{file copy -force $cand {_tcl_path(ref_cache_dcp)}}}",
            '      puts "OTTER_FLOW: incremental_ref_updated=$cand"',
            "      break",
            "    }",
            "  }",
            "}",
        ]
    if export_xsa:
        if xsa_path:
            xsa_expr = _tcl_path(Path(str(xsa_path)).expanduser().resolve())
        else:
            xsa_expr = (
                "[file join [get_property DIRECTORY [current_project]] ${top}.xsa]"
            )
        include_bit = " -include_bit" if eff_to == "write_bitstream" else ""
        lines += [
            f"set xsa {xsa_expr}",
            f"write_hw_platform -fixed{include_bit} -force -file $xsa",
            'puts "OTTER_FLOW: xsa=$xsa"',
        ]
    lines += ["close_project", "exit 0", ""]
    return "\n".join(lines)

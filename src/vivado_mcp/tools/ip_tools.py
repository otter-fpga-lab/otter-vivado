"""IP 配置、发现与调试工具：discover_ip_params / configure_ip / inspect_ip_params / compare_xci。

- discover_ip_params：按目录 VLNV（不污染工程）或已有 IP / BD cell 发现可用性与真实参数。
- configure_ip：IP 无关的安全创建/配置工具，统一支持独立 IP (.xci) 与 Block Design (.bd)，
  执行前校验器件支持与拼写，写入后强制回读验真、扫描静默忽略与使能开关漏开并输出 Tcl。
- inspect_ip_params：读取已有 IP 或 BD cell 的完整 CONFIG.* 文本清单。
- compare_xci：纯 Python 对比两个 .xci 文件差异，无需 Vivado 会话。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations

from vivado_mcp.analysis.ip_param_parser import parse_ip_params
from vivado_mcp.analysis.xci_parser import (
    compare_xci_configs,
    format_xci_compare,
    parse_xci,
)
from vivado_mcp.ip_configurator import (
    build_configure_ip_tcl,
    build_discover_ip_tcl,
    build_reproducible_tcl_snippet,
    bundled_ipcfg_tcl_path,
    normalize_config_dict,
    parse_configure_ip_output,
    parse_discover_ip_output,
    validate_ip_or_cell_name,
    validate_vlnv_hint,
)
from vivado_mcp.server import _NO_SESSION, _require_session, mcp
from vivado_mcp.tcl_scripts import INSPECT_IP_PARAMS


def _read_xci_offline(path: str) -> tuple[str, str, dict[str, str]]:
    """离线读取 .xci：JSON（2019+）优先，XML 旧格式尽力解析。返回 (vlnv, instance, CONFIG 参数)。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"XCI 文件不存在: {path}")
    text = p.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff").lstrip()
    if text.startswith("{"):
        data = json.loads(text)
        inst = data.get("ip_inst") or {}
        comp = (inst.get("parameters") or {}).get("component_parameters") or {}
        params: dict[str, str] = {}
        for name, entries in comp.items():
            val = entries[0].get("value", "") if isinstance(entries, list) and entries else entries
            params[str(name)] = "" if isinstance(val, (dict, list)) else str(val)
        return str(inst.get("component_reference", "")), str(inst.get("xci_name", "")), params
    cfg = parse_xci(str(p))
    pv = {k[len("PARAM_VALUE."):]: v for k, v in cfg.params.items() if k.startswith("PARAM_VALUE.")}
    vlnv = f"{cfg.ip_name}:{cfg.ip_version}" if cfg.ip_name else ""
    return vlnv, cfg.instance_name, pv or dict(cfg.params)


def _offline_xci_params(path: str, filter_keyword: str, max_params: int) -> dict[str, Any]:
    try:
        vlnv, inst, params = _read_xci_offline(path)
    except (OSError, ValueError) as e:
        return {"status": "error", "error_type": "XCI_PARSE_ERROR", "error_message": str(e)}
    kws = [k.strip().lower() for k in filter_keyword.split(",") if k.strip()]
    items = [
        {"key": f"CONFIG.{k}", "value": v}
        for k, v in sorted(params.items())
        if not kws or any(w in k.lower() for w in kws)
    ]
    cap = max(1, min(int(max_params), 300))
    res: dict[str, Any] = {
        "status": "ok",
        "source": "offline_xci",
        "vlnv": vlnv,
        "instance": inst,
        "total_params": len(items),
        "params": items[:cap],
        "notes": ["离线解析 .xci 已保存值；未校验器件/可选范围，需会话才能确认。"],
    }
    if len(items) > cap:
        res["truncated"] = True
    return res


def _compact_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


@mcp.tool()
async def compare_xci(
    file_a: str,
    file_b: str,
    show_all: bool = False,
    ctx: Context = None,
) -> str:
    """对比两个 XCI 文件的 IP 配置差异。

    无需 Vivado 会话，直接读取 XML 文件对比参数。
    适用于版本对比、不同板卡间配置迁移验证、调试 IP 参数差异。

    Args:
        file_a: 第一个 XCI 文件路径（如基准/正常配置）。
        file_b: 第二个 XCI 文件路径（如待检查/异常配置）。
        show_all: 是否显示所有参数（默认仅显示差异）。
    """
    # 解析两个 XCI 文件
    try:
        config_a = parse_xci(file_a)
    except (FileNotFoundError, ValueError) as e:
        return f"[ERROR] 文件 A 解析失败: {e}"

    try:
        config_b = parse_xci(file_b)
    except (FileNotFoundError, ValueError) as e:
        return f"[ERROR] 文件 B 解析失败: {e}"

    # 对比并格式化
    result = compare_xci_configs(config_a, config_b)
    return format_xci_compare(result, show_all=show_all)


@mcp.tool()
async def inspect_ip_params(
    ip_name: str,
    filter_keyword: str = "",
    session_id: str = "default",
    ctx: Context = None,
) -> str:
    """查询 IP 实例（独立 .xci 或 BD cell）的所有配置参数（含 GUI 中隐藏的参数）。

    通过 Vivado Tcl API 获取指定 IP / BD cell 的所有 CONFIG.* 属性及其当前值。
    支持按关键词过滤（如 "gt"、"loc"、"lane"），不区分大小写。

    Args:
        ip_name: IP 实例名称或 BD cell 路径（如 "xdma_0"、"/clk_wiz_0"）。
        filter_keyword: 可选过滤关键词（如 "gt"、"loc"、"lane"），不区分大小写。
        session_id: 目标会话 ID。
    """
    try:
        ip_name = validate_ip_or_cell_name(ip_name, "ip_name")
    except ValueError as e:
        return f"[ERROR] {e}"

    session = await _require_session(ctx, session_id)
    if not session:
        return _NO_SESSION.format(sid=session_id)

    # 执行 Tcl 脚本
    tcl = INSPECT_IP_PARAMS.format(ip_name=ip_name)
    try:
        result = await session.execute(tcl, timeout=30.0)
    except Exception as e:
        return f"[ERROR] 查询 IP 参数失败: {e}"

    # B2 同款守卫:命令失败时不要把错误文本送进 parser,
    # 否则会解析出"0 个参数"的假报告,真错误(如无项目打开)被丢弃
    if result.is_error:
        return (
            f"[ERROR] 查询 IP 参数失败(rc={result.return_code}):\n"
            f"{result.output}\n"
            "提示: 需要项目已打开(run_tcl 'open_project <path>.xpr')"
        )

    # 解析输出
    report = parse_ip_params(result.output, ip_name)

    if report is None:
        return f"[ERROR] IP '{ip_name}' 未找到。请确认 IP 实例名称正确且项目已打开。"

    return report.format(keyword=filter_keyword)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def discover_ip_params(
    vlnv: str = "",
    instance_name: str = "",
    filter_keyword: str = "",
    target: Literal["auto", "ip", "bd"] = "auto",
    list_params: bool = True,
    max_params: int = 80,
    session_id: str = "default",
    xci_path: str = "",
    ctx: Context = None,
) -> str:
    """发现任意 Vivado IP 的精确 VLNV、器件兼容性与真实 CONFIG.*（不污染工程目录）。

    传 ``vlnv``（如 ``"clk_wiz"``、``"*axi_gpio*"``）查目录并在用户缓存临时探针后清理；
    传 ``instance_name`` 直接读已有独立 IP (.xci) 或 BD cell (.bd)。
    可用 ``filter_keyword``（逗号分隔多词）与 ``max_params`` 控量；无会话传 ``xci_path`` 离线读。
    """
    if xci_path and not (vlnv or instance_name):
        return _compact_json(_offline_xci_params(xci_path, filter_keyword, max_params))
    try:
        tcl = build_discover_ip_tcl(
            vlnv=vlnv,
            instance_name=instance_name,
            target=target,
            filter_keyword=filter_keyword,
            list_params=list_params,
        )
    except ValueError as e:
        return _compact_json(
            {"status": "error", "error_type": "INVALID_INPUT", "error_message": str(e)}
        )

    session = await _require_session(ctx, session_id)
    if not session:
        if xci_path:
            return _compact_json(_offline_xci_params(xci_path, filter_keyword, max_params))
        return _compact_json(
            {
                "status": "error",
                "error_type": "NO_SESSION",
                "error_message": _NO_SESSION.format(sid=session_id),
                "hint": "无会话时可传 xci_path=<.xci 路径> 离线读取已保存参数。",
            }
        )

    try:
        result = await session.execute(tcl, timeout=60.0)
    except Exception as e:
        return _compact_json(
            {
                "status": "error",
                "error_type": "EXEC_ERROR",
                "error_message": f"发现 IP 参数失败: {e}",
            }
        )

    if result.is_error and "VMCP_IPD" not in result.output:
        return _compact_json(
            {
                "status": "error",
                "error_type": "TCL_ERROR",
                "error_message": result.output.strip(),
            }
        )

    parsed = parse_discover_ip_output(result.output, max_params=max_params)
    return _compact_json(parsed)


@mcp.tool()
async def configure_ip(
    name: str,
    config: dict[str, Any] | None = None,
    vlnv: str = "",
    target: Literal["auto", "ip", "bd"] = "auto",
    ip_dir: str = "",
    generate_targets: bool = False,
    dry_run: bool = False,
    session_id: str = "default",
    ctx: Context = None,
) -> str:
    """IP 无关的安全建/配工具（统一支持独立 .xci 与 BD cell），内置回读验真与防静默忽略。

    自动预检器件支持与参数拼写（纠错建议），原子写入并归类越界/依赖/只读错，
    回读判定 EXACT/NEAREST/REVERTED、检出静默忽略与使能开关漏开，返回可复现 tcl_snippet。
    ``config`` 键可省略 ``CONFIG.``；新建传 ``vlnv``；``dry_run=True`` 离线预览不连 Vivado。
    """
    try:
        clean_name = validate_ip_or_cell_name(name, "name")
        clean_vlnv = validate_vlnv_hint(vlnv, allow_glob=False) if vlnv else ""
        if target not in {"auto", "ip", "bd"}:
            raise ValueError("target 仅支持 'auto'、'ip' 或 'bd'。")
        norm_cfg = normalize_config_dict(config)
    except ValueError as e:
        return _compact_json(
            {"status": "error", "error_type": "INVALID_INPUT", "error_message": str(e)}
        )

    if dry_run:
        preview_kind = "bd" if target == "bd" else "ip"
        snippet = build_reproducible_tcl_snippet(
            name=clean_name,
            target_kind=preview_kind,
            vlnv=clean_vlnv,
            created=bool(clean_vlnv),
            effective_config=norm_cfg,
            ip_dir=ip_dir.strip(),
        )
        return _compact_json(
            {
                "status": "dry_run",
                "name": clean_name,
                "target_kind": preview_kind,
                "vlnv": clean_vlnv,
                "config": norm_cfg,
                "tcl_snippet": snippet,
                "helper_tcl_path": str(bundled_ipcfg_tcl_path()),
                "note": (
                    "dry_run=True 未连接或修改任何 Vivado 会话；"
                    "去掉 dry_run 后将在当前会话安全应用并回读验真。"
                ),
            }
        )

    session = await _require_session(ctx, session_id)
    if not session:
        return _compact_json(
            {
                "status": "error",
                "error_type": "NO_SESSION",
                "error_message": _NO_SESSION.format(sid=session_id),
            }
        )

    tcl = build_configure_ip_tcl(
        name=clean_name,
        config=norm_cfg,
        vlnv=clean_vlnv,
        target=target,
        ip_dir=ip_dir,
        generate_targets=generate_targets,
    )
    timeout = 180.0 if generate_targets else 120.0
    try:
        result = await session.execute(tcl, timeout=timeout)
    except Exception as e:
        return _compact_json(
            {
                "status": "error",
                "error_type": "EXEC_ERROR",
                "error_message": f"配置 IP 失败: {e}",
            }
        )

    if result.is_error and "VMCP_IPC" not in result.output:
        return _compact_json(
            {
                "status": "error",
                "error_type": "TCL_ERROR",
                "error_message": result.output.strip(),
            }
        )

    parsed = parse_configure_ip_output(
        result.output,
        name=clean_name,
        requested_config=norm_cfg,
        ip_dir=ip_dir.strip(),
    )
    return _compact_json(parsed)

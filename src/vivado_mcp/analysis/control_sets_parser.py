"""Vivado report_control_sets / report_high_fanout_nets 通用离线解析器。

支持 7-Series（Slice）、UltraScale / UltraScale+ / Versal（CLB）及复旦微 Vivado 派生版：
- ``parse_control_sets``：提取总控制集数、最低理论值、综合/物理优化复制增量、未用寄存器位、
  低扇出控制集直方图、同步/异步复位与 CE 分布，以及 ``-verbose`` 下的按模块碎片归属。
- ``parse_high_fanout_nets``：提取 Top 高扇出网表、扇出数与驱动类型。
"""

from __future__ import annotations

import re
from typing import Any

_RE_HEADER_KV = re.compile(
    r"^\|\s*(Tool Version|Design|Device)\s*:\s*(.+?)\s*$",
    re.MULTILINE,
)
_RE_SUMMARY_ROW = re.compile(r"^\|\s*(.+?)\s*\|\s*(\d+)\s*\|$", re.MULTILINE)
_RE_HIST_BUCKET = re.compile(
    r"^\|\s*((?:>=|<=|<|>)\s*\d+(?:\s*to\s*(?:<|<=)\s*\d+)?)\s*\|\s*(\d+)\s*\|$",
    re.MULTILINE,
)
_RE_HIST_UPPER = re.compile(r"<\s*(\d+)")
_RE_FF_DIST_ROW = re.compile(
    r"^\|\s*(Yes|No)\s*\|\s*(Yes|No)\s*\|\s*(Yes|No)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|$",
    re.MULTILINE | re.IGNORECASE,
)
_RE_DETAIL_ROW = re.compile(
    r"^\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*([0-9.]+)\s*\|$",
    re.MULTILINE,
)
_RE_HF_ROW = re.compile(
    r"^\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|\s*([^|]+?)\s*\|$",
    re.MULTILINE,
)


def is_control_sets_text(text: str) -> bool:
    """判断文本是否为 Vivado ``report_control_sets`` 报告。"""
    head = text[:8000]
    return (
        "Control Set Information" in head
        or "Total control sets" in head
        or "report_control_sets" in head
    )


def is_high_fanout_text(text: str) -> bool:
    """判断文本是否为 Vivado ``report_high_fanout_nets`` 报告。"""
    head = text[:8000]
    return (
        "High Fanout Nets" in head
        or "report_high_fanout_nets" in head
        or ("| Net Name" in head and "| Fanout" in head)
    )


def _top_module_from_signal(sig: str) -> str:
    cleaned = sig.strip().lstrip("~")
    if not cleaned:
        return "(none)"
    parts = [p for p in cleaned.split("/") if p]
    if not parts:
        return "(top)"
    if len(parts) == 1:
        return "(top)"
    return parts[0]


def parse_control_sets(text: str, *, top_modules: int = 8) -> dict[str, Any]:
    """解析 Vivado ``report_control_sets [-verbose]`` 输出为结构化字典。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    header: dict[str, str] = {}
    for m in _RE_HEADER_KV.finditer(text[:3000]):
        header[m.group(1).strip().lower().replace(" ", "_")] = m.group(2).strip()

    # 按章节切分，避免 Summary 与 Histogram 同名字段互相干扰
    sec_summary = ""
    sec_hist = ""
    sec_dist = ""
    sec_detail = ""
    markers = list(
        re.finditer(
            r"^(?:1\.\s*Summary|2\.\s*Histogram|3\.\s*Flip-Flop Distribution|"
            r"4\.\s*Detailed Control Set Information)\s*$",
            text,
            re.MULTILINE,
        )
    )
    if markers:
        for idx, m in enumerate(markers):
            start = m.end()
            end = markers[idx + 1].start() if idx + 1 < len(markers) else len(text)
            title = m.group(0).strip()
            body = text[start:end]
            if title.startswith("1."):
                sec_summary = body
            elif title.startswith("2."):
                sec_hist = body
            elif title.startswith("3."):
                sec_dist = body
            elif title.startswith("4."):
                sec_detail = body
    else:
        sec_summary = text
        sec_hist = text
        sec_dist = text
        sec_detail = text

    summary: dict[str, int] = {}
    for m in _RE_SUMMARY_ROW.finditer(sec_summary):
        label = m.group(1).strip().lower()
        val = int(m.group(2))
        if label == "total control sets":
            summary["total_control_sets"] = val
        elif label.startswith("minimum number of control sets"):
            summary["min_control_sets"] = val
        elif "synthesis replication" in label and "physical" not in label:
            summary["synth_replication_added"] = val
        elif "physical synthesis replication" in label:
            summary["physopt_replication_added"] = val
        elif "unused register locations" in label:
            summary["unused_register_locations"] = val

    histogram: dict[str, int] = {}
    low_lt4 = 0
    low_lt8 = 0
    low_lt16 = 0
    for m in _RE_HIST_BUCKET.finditer(sec_hist):
        bucket = " ".join(m.group(1).split())
        cnt = int(m.group(2))
        histogram[bucket] = cnt
        mu = _RE_HIST_UPPER.search(bucket)
        if mu:
            upper = int(mu.group(1))
            if upper <= 4:
                low_lt4 += cnt
            if upper <= 8:
                low_lt8 += cnt
            if upper <= 16:
                low_lt16 += cnt

    total_ff = 0
    total_sites = 0
    no_reset_ff = 0
    sync_reset_ff = 0
    async_reset_ff = 0
    ce_ff = 0
    for m in _RE_FF_DIST_ROW.finditer(sec_dist):
        has_ce = m.group(1).lower() == "yes"
        has_sync = m.group(2).lower() == "yes"
        has_async = m.group(3).lower() == "yes"
        regs = int(m.group(4))
        sites = int(m.group(5))
        total_ff += regs
        total_sites += sites
        if has_ce:
            ce_ff += regs
        if has_async:
            async_reset_ff += regs
        elif has_sync:
            sync_reset_ff += regs
        else:
            no_reset_ff += regs

    mod_stats: dict[str, dict[str, int]] = {}
    detail_rows = 0
    for m in _RE_DETAIL_ROW.finditer(sec_detail):
        clk, ce, rst = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
        bel_cnt = int(m.group(5))
        detail_rows += 1
        owner_sig = ce or rst or clk
        mod = _top_module_from_signal(owner_sig)
        slot = mod_stats.setdefault(mod, {"total_sets": 0, "sets_le4": 0, "sets_le8": 0})
        slot["total_sets"] += 1
        if bel_cnt <= 4:
            slot["sets_le4"] += 1
        if bel_cnt <= 8:
            slot["sets_le8"] += 1

    total_sets = summary.get("total_control_sets", detail_rows)
    lt8_pct = round(low_lt8 * 100.0 / total_sets, 1) if total_sets > 0 else 0.0
    async_pct = round(async_reset_ff * 100.0 / total_ff, 1) if total_ff > 0 else 0.0

    ranked_mods = sorted(
        ({"module": k, **v} for k, v in mod_stats.items()),
        key=lambda it: (it["sets_le8"], it["total_sets"]),
        reverse=True,
    )[: max(1, top_modules)]

    return {
        "kind": "control_sets",
        "design": header.get("design", ""),
        "device": header.get("device", ""),
        "tool_version": header.get("tool_version", ""),
        "summary": summary,
        "total_control_sets": total_sets,
        "low_fanout_lt4": low_lt4,
        "low_fanout_lt8": low_lt8,
        "low_fanout_lt16": low_lt16,
        "low_fanout_lt8_pct": lt8_pct,
        "histogram": histogram,
        "flip_flop_distribution": {
            "total_registers": total_ff,
            "total_slices_or_clbs": total_sites,
            "no_reset_ff": no_reset_ff,
            "sync_reset_ff": sync_reset_ff,
            "async_reset_ff": async_reset_ff,
            "async_reset_pct": async_pct,
            "ce_ff": ce_ff,
        },
        "detail_rows": detail_rows,
        "top_fragmented_modules": ranked_mods,
    }


def format_control_sets_report(parsed: dict[str, Any]) -> str:
    """将 ``parse_control_sets`` 结果格式化为紧凑可读摘要。"""
    s = parsed.get("summary") or {}
    ff = parsed.get("flip_flop_distribution") or {}
    lines = ["=== 控制集分析 (report_control_sets) ==="]
    meta_parts = [
        p
        for p in (parsed.get("design"), parsed.get("device"), parsed.get("tool_version"))
        if p
    ]
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    total = int(parsed.get("total_control_sets") or 0)
    min_cs = s.get("min_control_sets")
    unused = s.get("unused_register_locations")
    lines.append(
        f"总控制集: {total}"
        + (f"（理论下限 {min_cs}）" if min_cs is not None else "")
        + f" | 低扇出 <4: {parsed.get('low_fanout_lt4', 0)}"
        + f" · <8: {parsed.get('low_fanout_lt8', 0)} ({parsed.get('low_fanout_lt8_pct', 0.0)}%)"
        + f" · <16: {parsed.get('low_fanout_lt16', 0)}"
    )
    if unused is not None:
        lines.append(f"寄存器所在 Slice/CLB 未用寄存器槽位: {unused}")
    if ff.get("total_registers"):
        lines.append(
            f"FF 分布 (共 {ff['total_registers']}): "
            f"无复位 {ff['no_reset_ff']} | 同步复位 {ff['sync_reset_ff']} | "
            f"异步复位 {ff['async_reset_ff']} ({ff['async_reset_pct']}%) | 含 CE {ff['ce_ff']}"
        )
    mods = parsed.get("top_fragmented_modules") or []
    if mods:
        lines.append("低扇出控制集归属 Top 模块:")
        for item in mods:
            lines.append(
                f"  - {item['module']}: <=8 BEL 共 {item['sets_le8']} 个"
                f"（<=4 BEL: {item['sets_le4']}，总计 {item['total_sets']}）"
            )
    return "\n".join(lines)


def parse_high_fanout_nets(text: str, *, top_n: int = 15) -> dict[str, Any]:
    """解析 Vivado ``report_high_fanout_nets`` 表格为结构化列表。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    header: dict[str, str] = {}
    for m in _RE_HEADER_KV.finditer(text[:3000]):
        header[m.group(1).strip().lower().replace(" ", "_")] = m.group(2).strip()
    nets: list[dict[str, Any]] = []
    for m in _RE_HF_ROW.finditer(text):
        net_name = m.group(1).strip()
        if net_name.lower() in {"net name", "name"}:
            continue
        fanout = int(m.group(2))
        driver = m.group(3).strip()
        nets.append({"net": net_name, "fanout": fanout, "driver_type": driver})
        if len(nets) >= max(1, top_n):
            break
    return {
        "kind": "high_fanout_nets",
        "design": header.get("design", ""),
        "device": header.get("device", ""),
        "count": len(nets),
        "nets": nets,
    }


def format_high_fanout_report(parsed: dict[str, Any]) -> str:
    """将 ``parse_high_fanout_nets`` 结果格式化为紧凑可读摘要。"""
    lines = ["=== 高扇出网表 (report_high_fanout_nets) ==="]
    nets = parsed.get("nets") or []
    if not nets:
        lines.append("（未解析到高扇出网表条目）")
        return "\n".join(lines)
    for item in nets:
        lines.append(
            f"  - fanout={item['fanout']:>6d} | {item['driver_type']:<10s} | {item['net']}"
        )
    return "\n".join(lines)

"""Vivado report_power 与拥塞/切片打包故障（Place 30-487）通用离线解析器。

兼容 7-Series、UltraScale / UltraScale+、Versal 及复旦微派生 Vivado 输出；
自动规范化 Windows CRLF 换行，并跳过 ``power.rpt`` 目录里的同名 ``3.1 By Hierarchy`` 行。
"""

from __future__ import annotations

import re
from typing import Any

_RE_HEADER_KV = re.compile(
    r"^\|\s*(Tool Version|Design|Device|Design State|Grade|Process)\s*:\s*(.+?)\s*$",
    re.MULTILINE,
)
_RE_POWER_SUMMARY_ROW = re.compile(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$", re.MULTILINE)
_RE_POWER_COMPONENT_ROW = re.compile(
    r"^\|\s*([^|]+?)\s*\|\s*(<?[0-9.]+)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|$",
    re.MULTILINE,
)
_RE_POWER_HIER_ROW = re.compile(r"^\| (\s*)([^|\s][^|]*?)\s*\|\s*(<?[0-9.]+)\s*\|$")
_RE_CONG_DIR_ROW = re.compile(
    r"^\|\s*(North|South|East|West)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$",
    re.MULTILINE | re.IGNORECASE,
)
_RE_PLACE_30_487 = re.compile(
    r"^(?:ERROR:\s*)?\[?Place\s+30-487\]?[^\n]*$",
    re.MULTILINE,
)
_RE_ROUTE_OVERLAP = re.compile(
    r"^Phase\s+[^\n]*?(?:Rip-up|Initial Routing|Overlap)[^\n]*$|"
    r"^.*Number of Nodes with overlaps\s*=\s*\d+.*$|"
    r"^.*(?:CONGESTION|Over-utilized|Congested).*$",
    re.MULTILINE | re.IGNORECASE,
)
_RE_REGION_SIZE = re.compile(r"(\d+)\s*x\s*(\d+)", re.IGNORECASE)


def _normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _parse_watts(raw: str) -> float | None:
    s = raw.strip()
    if not s or s in {"---", "NA"}:
        return None
    if s.startswith("<"):
        try:
            return float(s[1:].strip())
        except ValueError:
            return None
    try:
        return float(s)
    except ValueError:
        return None


def _region_hotspot_score(region: str) -> int:
    m = _RE_REGION_SIZE.search(region or "")
    if not m:
        return 0
    return max(int(m.group(1)), int(m.group(2)))


def is_power_report_text(text: str) -> bool:
    """判断文本是否为 Vivado ``report_power`` 报告。"""
    head = _normalize_text(text[:10000])
    return "Power Report" in head and (
        "Total On-Chip Power" in head or "1.1 On-Chip Components" in head
    )


def is_congestion_report_text(text: str) -> bool:
    """判断文本是否为包含拥塞表或 ``Place 30-487`` 切片打包超限的报告/日志。"""
    sample = _normalize_text(text)
    if "Place 30-487" in sample:
        return True
    if "Global Congestion" in sample and "Short Congestion" in sample:
        return True
    if "Initial Estimated Congestion" in sample or "Congestion Report" in sample:
        return True
    return False


def parse_power_report(text: str, *, top_n: int = 15) -> dict[str, Any]:
    """解析 Vivado ``report_power`` 文本为结构化字典。"""
    norm = _normalize_text(text)
    header: dict[str, str] = {}
    for m in _RE_HEADER_KV.finditer(norm[:3500]):
        header[m.group(1).strip().lower().replace(" ", "_")] = m.group(2).strip()

    summary: dict[str, Any] = {
        "total_w": None,
        "dynamic_w": None,
        "static_w": None,
        "junction_temp_c": None,
        "max_ambient_c": None,
        "effective_tja": None,
        "confidence_level": "",
        "saif_file": "",
        "nets_matched": "",
    }
    sec1_m = re.search(
        r"^1\.\s*Summary\s*\n-+\s*\n(.*?)(?=\n1\.1\s+On-Chip Components|\Z)",
        norm,
        re.MULTILINE | re.DOTALL,
    )
    if sec1_m:
        for m in _RE_POWER_SUMMARY_ROW.finditer(sec1_m.group(1)):
            k = m.group(1).strip().lower()
            v = m.group(2).strip()
            if k.startswith("total on-chip power"):
                summary["total_w"] = _parse_watts(v)
            elif k.startswith("dynamic (w)"):
                summary["dynamic_w"] = _parse_watts(v)
            elif k.startswith("device static (w)"):
                summary["static_w"] = _parse_watts(v)
            elif k.startswith("junction temperature"):
                summary["junction_temp_c"] = _parse_watts(v)
            elif k.startswith("max ambient"):
                summary["max_ambient_c"] = _parse_watts(v)
            elif k.startswith("effective tja"):
                summary["effective_tja"] = _parse_watts(v)
            elif k == "confidence level":
                summary["confidence_level"] = v
            elif k == "simulation activity file":
                summary["saif_file"] = v
            elif k == "design nets matched":
                summary["nets_matched"] = v

    components: list[dict[str, Any]] = []
    sec11_m = re.search(
        r"^1\.1\s+On-Chip Components\s*\n-+\s*\n"
        r"(.*?)(?=\n1\.2\s+|\n1\.3\s+|\n2\.\s+|\n3\.\s+|\n3\.1\s+|\Z)",
        norm,
        re.MULTILINE | re.DOTALL,
    )
    if sec11_m:
        for m in _RE_POWER_COMPONENT_ROW.finditer(sec11_m.group(1)):
            raw_name = m.group(1)
            name = raw_name.strip()
            if not name or name.lower() in {"on-chip", "total", "static power"}:
                continue
            indent = len(raw_name) - len(raw_name.lstrip())
            components.append(
                {
                    "name": name,
                    "is_subitem": indent >= 2,
                    "power_w": _parse_watts(m.group(2)),
                    "power_raw": m.group(2).strip(),
                    "used": m.group(3).strip(),
                    "available": m.group(4).strip(),
                    "util_pct": m.group(5).strip(),
                }
            )

    # 跳过目录里的同名 "3.1 By Hierarchy" 行：要求后续存在下划线分割及 "| Name | Power (W) |" 表头
    hierarchy: list[dict[str, Any]] = []
    hier_m = re.search(
        r"^3\.1\s+By Hierarchy\s*\n-+\s*\n.*?^\|\s*Name\s*\|\s*Power\s*\(W\)\s*\|\s*\n"
        r"(.*?)(?=\n3\.2\s+|\n\n\s*$|\Z)",
        norm,
        re.MULTILINE | re.DOTALL,
    )
    if hier_m:
        for line in hier_m.group(1).splitlines():
            stripped = line.strip()
            if not stripped.startswith("|") or stripped.startswith("+"):
                continue
            rm = _RE_POWER_HIER_ROW.match(line)
            if not rm:
                continue
            spaces = rm.group(1)
            name = rm.group(2).strip()
            if name.lower() == "name":
                continue
            pw_raw = rm.group(3).strip()
            pw = _parse_watts(pw_raw)
            depth = len(spaces) // 2
            hierarchy.append(
                {
                    "name": name,
                    "depth": depth,
                    "power_w": pw if pw is not None else 0.0,
                    "power_raw": pw_raw,
                }
            )

    sub_modules = [row for row in hierarchy if row["depth"] >= 1]
    sub_modules.sort(key=lambda r: (r["power_w"], -r["depth"]), reverse=True)
    top_modules = sub_modules[: max(1, int(top_n))]

    return {
        "header": header,
        "summary": summary,
        "components": components,
        "hierarchy": hierarchy,
        "top_modules": top_modules,
    }


def format_power_report(
    data: dict[str, Any], *, max_depth: int = 3, top_n: int = 15
) -> str:
    """将 ``parse_power_report`` 结果格式化为紧凑可读摘要。"""
    hdr = data.get("header") or {}
    sm = data.get("summary") or {}
    lines: list[str] = ["## Vivado 功耗报告摘要"]
    meta = [
        f"Design={hdr.get('design')}" if hdr.get("design") else "",
        f"Device={hdr.get('device')}" if hdr.get("device") else "",
        f"State={hdr.get('design_state')}" if hdr.get("design_state") else "",
        f"Tool={hdr.get('tool_version')}" if hdr.get("tool_version") else "",
    ]
    meta_txt = " | ".join(m for m in meta if m)
    if meta_txt:
        lines.append(meta_txt)

    def _fw(val: float | None) -> str:
        return f"{val:.3f} W" if isinstance(val, (int, float)) else "NA"

    tj = sm.get("junction_temp_c")
    tj_txt = f"{tj:.1f} C" if isinstance(tj, (int, float)) else "NA"
    conf = str(sm.get("confidence_level") or "Unknown")
    saif = str(sm.get("saif_file") or "---")
    lines.append(
        f"- **总功耗**: {_fw(sm.get('total_w'))} | "
        f"Dynamic {_fw(sm.get('dynamic_w'))} | "
        f"Static {_fw(sm.get('static_w'))} | Tj {tj_txt}"
    )
    lines.append(f"- **Confidence**: {conf} | **SAIF**: {saif}")

    if conf.lower() == "low" or saif in {"", "---"}:
        lines.append(
            "- **注意**：当前为 Vectorless 估算（Confidence="
            f"{conf}），跨架构对比或功耗定案请结合 SAIF 实帧仿真或实板功耗复测。"
        )

    comps = [c for c in (data.get("components") or []) if not c.get("is_subitem")]
    if comps:
        comps_sorted = sorted(
            comps, key=lambda c: float(c.get("power_w") or 0.0), reverse=True
        )
        lines.append("\n### On-Chip 分项功耗")
        lines.append("| 类别 | Power (W) | Used | Util (%) |")
        lines.append("|---|---:|---:|---:|")
        for c in comps_sorted[:12]:
            lines.append(
                f"| {c['name']} | {c['power_raw']} | "
                f"{c.get('used') or '-'} | {c.get('util_pct') or '-'} |"
            )

    top_mods = [
        m
        for m in (data.get("hierarchy") or [])
        if 1 <= int(m.get("depth") or 0) <= max(1, int(max_depth))
    ]
    top_mods.sort(
        key=lambda r: (float(r.get("power_w") or 0.0), -int(r.get("depth") or 0)),
        reverse=True,
    )
    if not top_mods:
        top_mods = list(data.get("top_modules") or [])
    if top_mods:
        lines.append(f"\n### Top {min(len(top_mods), int(top_n))} 层级模块功耗")
        lines.append("| 模块 | 深度 | Power (W) |")
        lines.append("|---|---:|---:|")
        for m in top_mods[: max(1, int(top_n))]:
            lines.append(f"| {m['name']} | L{m['depth']} | {m['power_raw']} |")

    return "\n".join(lines)


def parse_congestion_report(text: str) -> dict[str, Any]:
    """解析 Vivado 拥塞表（Global/Short Congestion）与 ``Place 30-487`` 报错。"""
    norm = _normalize_text(text)
    directions: list[dict[str, Any]] = []
    seen_dirs: dict[str, dict[str, Any]] = {}
    for m in _RE_CONG_DIR_ROW.finditer(norm):
        direction = m.group(1).strip().capitalize()
        g_reg = m.group(2).strip()
        s_reg = m.group(3).strip()
        if not (_RE_REGION_SIZE.search(g_reg) or _RE_REGION_SIZE.search(s_reg)):
            continue
        entry = {
            "direction": direction,
            "global_region": g_reg,
            "short_region": s_reg,
            "max_region": max(_region_hotspot_score(g_reg), _region_hotspot_score(s_reg)),
        }
        seen_dirs[direction] = entry
    for d in ("North", "South", "East", "West"):
        if d in seen_dirs:
            directions.append(seen_dirs[d])

    place_errors: list[str] = []
    for m in _RE_PLACE_30_487.finditer(norm):
        line = m.group(0).strip()
        if line not in place_errors:
            place_errors.append(line)

    overlap_lines: list[str] = []
    for m in _RE_ROUTE_OVERLAP.finditer(norm):
        line = m.group(0).strip()
        if "Number of Nodes with overlaps" in line or "Over-utilized" in line:
            overlap_lines.append(line)
    overlap_lines = overlap_lines[-12:]

    hotspots = [d for d in directions if int(d.get("max_region") or 0) >= 16]
    return {
        "directions": directions,
        "hotspots": hotspots,
        "place_30_487_errors": place_errors[:10],
        "overlap_lines": overlap_lines,
    }


def format_congestion_report(data: dict[str, Any]) -> str:
    """将 ``parse_congestion_report`` 结果格式化为紧凑诊断摘要。"""
    lines: list[str] = ["## Vivado 拥塞与切片打包诊断"]
    dirs = data.get("directions") or []
    if dirs:
        lines.append("\n### 方向拥塞表（取最后一次报告）")
        lines.append("| 方向 | Global Congestion | Short Congestion | 标记 |")
        lines.append("|---|---|---|---|")
        for d in dirs:
            score = int(d.get("max_region") or 0)
            flag = "严重热点" if score >= 32 else ("需关注" if score >= 16 else "正常")
            lines.append(
                f"| {d['direction']} | {d['global_region']} | {d['short_region']} | {flag} |"
            )

    errs = data.get("place_30_487_errors") or []
    if errs:
        lines.append("\n### Place 30-487 切片打包超限")
        for err in errs:
            lines.append(f"- `{err[:240]}`")

    overlaps = data.get("overlap_lines") or []
    if overlaps:
        lines.append("\n### 布线重叠/拥塞摘要（尾部）")
        for ov in overlaps[-8:]:
            lines.append(f"- `{ov[:200]}`")

    hints: list[str] = []
    if errs or any("SLICEM" in e or "LUTRAM" in e for e in errs):
        hints.append(
            "检查 SLICEM（DistRAM / SRL）占比是否饱和；必要时改映射 BRAM 或减少宽移位寄存器。"
        )
    if data.get("hotspots") or overlaps:
        hints.append(
            "检查控制集碎片（report_control_sets）、高扇出控制网、长 DSP 级联与宽 MUX 扇入。"
        )
    if not dirs and not errs and not overlaps:
        lines.append("- 未提取到方向拥塞表或 Place 30-487 错误行。")
    if hints:
        lines.append("\n### 排查建议")
        for h in hints:
            lines.append(f"- {h}")

    return "\n".join(lines)

"""Vivado report_utilization 解析器。

把 ``report_utilization -return_string`` 输出的多个资源表格解析为
结构化数据,重点提取 xc7a35t 等小型 FPGA 常见瓶颈资源(LUT/FF/BRAM/DSP/IO)。

纯 Python 模块,不依赖 Vivado 进程。
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field

# ============================================================== #
#  数据结构
# ============================================================== #


@dataclass(frozen=True)
class ResourceUsage:
    """单项资源占用(如 LUT/FF/BRAM)。"""
    name: str        # 资源名称(如 "Slice LUTs")
    used: int | float  # 已用数量；Block RAM Tile 可为 0.5 等分数
    available: int   # 总可用数
    percent: float   # 使用百分比 0-100

    @property
    def is_critical(self) -> bool:
        """占用超过 90% 视为危险(布线/时序可能炸)。"""
        return self.percent >= 90.0

    @property
    def is_warning(self) -> bool:
        """占用 70-90% 区间视为预警。"""
        return 70.0 <= self.percent < 90.0


@dataclass
class UtilizationReport:
    """完整资源占用报告。"""
    resources: list[ResourceUsage] = field(default_factory=list)
    # Block RAM 子表行(RAMB36/FIFO* 等),仅 detail 输出用,不进 resources。
    # "RAMB36E1 only" 这类行真实报告里 Available/Util% 单元格为空 → 记 0。
    bram_detail: list[ResourceUsage] = field(default_factory=list)
    # 格式不识别时的说明(有表格行但所有表头都无法定位列),正常为空
    parse_error: str = ""

    def get(self, name: str) -> ResourceUsage | None:
        """按名称(大小写不敏感)查找资源项。"""
        for r in self.resources:
            if r.name.lower() == name.lower():
                return r
        return None

    def to_dict(self) -> dict:
        return {
            "resources": [asdict(r) for r in self.resources],
            "critical": [r.name for r in self.resources if r.is_critical],
            "warning": [r.name for r in self.resources if r.is_warning],
            "parse_error": self.parse_error,
        }


# ============================================================== #
#  表格解析
# ============================================================== #

# 核心资源保留报告原名，兼容 7 系列 Slice 与 UltraScale CLB 命名。
_CORE_RESOURCES = (
    "Slice LUTs",
    "CLB LUTs",
    "LUT as Logic",
    "LUT as Memory",
    "Slice Registers",
    "CLB Registers",
    "Register as Flip Flop",
    "Block RAM Tile",
    "URAM",
    "UltraRAM",
    "DSPs",
    "Bonded IOB",
    "BUFGCTRL",
    "MMCME2_ADV",
    "PLLE2_ADV",
)

# Memory 表的 Block RAM 子行(detail=True 时输出,不进 resources)
_BRAM_DETAIL_RESOURCES = (
    "RAMB36/FIFO*",
    "RAMB36E1 only",
    "RAMB18",
    "RAMB18E1 only",
)


def _split_cells(line: str) -> list[str] | None:
    """把 ``| a | b | c |`` 表格行拆成单元格列表;非表格行返回 None。"""
    s = line.strip()
    if len(s) < 2 or not (s.startswith("|") and s.endswith("|")):
        return None
    return [c.strip() for c in s[1:-1].split("|")]


def parse_utilization(raw_text: str) -> UtilizationReport:
    """从 report_utilization 输出解析出核心资源占用。

    注意:Vivado 原始报告包含多个表格(CLB Logic/Memory/IO/Clocking...)
    我们只抽取核心资源行,避免噪音。

    列索引从表头动态定位:2019.1 是 Name|Used|Fixed|Available|Util% 五列,
    Vivado 2020.1+ 在 Fixed 后多一列 Prohibited —— 按固定位置取列会整列错位
    (available=0、percent=资源总数,产出假 CRITICAL)。
    有表格行但解析不出任何核心资源时,设置 parse_error 显式报告降级
    (区分"表头不识别"与"表头可识别但行名不在收录集")，而不是静默返回空结果。
    Block RAM Tile 的 Used 可为 0.5，不取整或静默丢弃；非法数字明确降级。
    """
    resources: list[ResourceUsage] = []
    bram_detail: list[ResourceUsage] = []
    seen: set[str] = set()
    seen_detail: set[str] = set()

    # 当前表格的列索引 (used, available, util%),由最近一个表头行决定
    col: tuple[int, int, int] | None = None
    saw_table_row = False
    saw_known_header = False
    invalid_resources: list[str] = []

    for line in raw_text.splitlines():
        cells = _split_cells(line)
        if cells is None:
            continue
        saw_table_row = True

        # 表头行:动态定位列索引(兼容 2020.1+ 的 Prohibited 列)
        if "Used" in cells:
            try:
                col = (cells.index("Used"), cells.index("Available"), cells.index("Util%"))
                saw_known_header = True
            except ValueError:
                # 有 Used 但缺 Available/Util% 的未知表头:本表数据行不解析
                col = None
            continue

        if col is None:
            continue
        used_i, avail_i, pct_i = col
        if len(cells) <= max(used_i, avail_i, pct_i):
            continue

        raw_name = cells[0]
        canon_name = raw_name.rstrip("*").strip()
        # 去重(同名资源可能在多个表格出现),只收核心资源/BRAM 子行。
        # Vivado 2024.x 在报告中会在行名末尾附加脚注星号（如 "Slice LUTs*" / "CLB LUTs*"）
        # 并在极小百分比处输出 "<0.01"，需规范化后解析。
        if canon_name in _CORE_RESOURCES and canon_name not in seen:
            try:
                used = float(cells[used_i])
                avail = int(cells[avail_i])
                pct_text = cells[pct_i].lstrip("<").strip()
                pct = float(pct_text)
                if not math.isfinite(used) or not math.isfinite(pct):
                    raise ValueError("资源数值非有限值")
                if used < 0 or avail < 0 or pct < 0:
                    raise ValueError("资源数值不能为负")
                if used.is_integer():
                    used = int(used)
                elif canon_name != "Block RAM Tile":
                    raise ValueError("该资源数量应为整数")
            except ValueError:
                invalid_resources.append(canon_name)
                continue
            seen.add(canon_name)
            resources.append(
                ResourceUsage(name=canon_name, used=used, available=avail, percent=pct)
            )
        elif raw_name in _BRAM_DETAIL_RESOURCES and raw_name not in seen_detail:
            # 子行(如 "RAMB36E1 only")的 Available/Util% 单元格可能为空 → 记 0
            try:
                used = int(cells[used_i])
            except ValueError:
                continue
            try:
                avail = int(cells[avail_i]) if cells[avail_i] else 0
                pct_text = cells[pct_i].lstrip("<").strip() if cells[pct_i] else ""
                pct = float(pct_text) if pct_text else 0.0
            except ValueError:
                avail, pct = 0, 0.0
            seen_detail.add(raw_name)
            bram_detail.append(
                ResourceUsage(name=raw_name, used=used, available=avail, percent=pct)
            )

    parse_error = ""
    if invalid_resources:
        parse_error = (
            "部分资源数值无法解析：" + ", ".join(dict.fromkeys(invalid_resources))
            + "。已解析项仅供局部参考，请核对报告原文。"
        )
    elif not resources and saw_table_row:
        if saw_known_header:
            # 表头能定位列,但没有任何数据行命中收录的核心资源名:
            parse_error = (
                "资源报告表头可识别(Used/Available/Util%),但没有任何行名"
                "命中收录的核心资源(Slice/CLB LUTs 等)。请保留实际器件的报告原名，"
                '请用 run_tcl("report_utilization -return_string") 查看原始报告。'
            )
        else:
            parse_error = (
                "资源报告格式不识别:检测到表格行,但没有任何表头包含 "
                "Used/Available/Util% 列。可能是不支持的 Vivado 版本格式,"
                '请用 run_tcl("report_utilization -return_string") 查看原始报告。'
            )

    return UtilizationReport(
        resources=resources, bram_detail=bram_detail, parse_error=parse_error
    )


def format_utilization_report(report: UtilizationReport, detail: bool = False) -> str:
    """格式化为人类可读的中文报告,高亮危险/预警项。

    Args:
        report: parse_utilization 的解析结果。
        detail: True 时末尾附加 Block RAM 明细段(RAMB36/FIFO* / RAMB36E1 only /
            RAMB18 的 used/available)。默认 False,输出与原有格式逐字节一致。
    """
    if not report.resources:
        if report.parse_error:
            return f"[DEGRADED] {report.parse_error}"
        return ("未解析到资源占用数据。请确认已跑过综合或实现,"
                "再在 open_run 后调用本工具。")

    lines: list[str] = ["=== 资源占用摘要 ==="]
    if report.parse_error:
        lines.insert(0, f"[DEGRADED] {report.parse_error}")
    has_critical = any(r.is_critical for r in report.resources)
    has_warning = any(r.is_warning for r in report.resources)

    if has_critical:
        lines.insert(0, "!! 资源超限风险 !!")
    elif has_warning:
        lines.insert(0, "[!] 资源接近上限")

    # 按百分比降序,用户一眼看到瓶颈
    sorted_res = sorted(report.resources, key=lambda r: r.percent, reverse=True)
    for r in sorted_res:
        flag = ""
        if r.is_critical:
            flag = " [CRITICAL]"
        elif r.is_warning:
            flag = " [WARN]"
        lines.append(
            f"  {r.name:<30s} {r.used:>7} / {r.available:<7d}  "
            f"({r.percent:5.2f}%){flag}"
        )

    if has_critical:
        lines.append("")
        lines.append("建议:")
        lines.append("  - 资源占用 > 90% 会导致布线拥塞,甚至时序无法收敛")
        lines.append("  - 考虑优化 RTL(共享资源 / 减少并行度)或换更大芯片")
    elif has_warning:
        lines.append("")
        lines.append("建议: 资源占用偏高,留意后续功能扩展的余量。")

    # Block RAM 明细(detail=True 时输出;detail=False 路径完全不变)
    if detail:
        lines.append("")
        lines.append("--- Block RAM 明细 ---")
        if report.bram_detail:
            for r in report.bram_detail:
                if r.available > 0:
                    lines.append(
                        f"  {r.name:<30s} {r.used:>7d} / {r.available:<7d}  "
                        f"({r.percent:5.2f}%)"
                    )
                else:
                    # "RAMB36E1 only" 行原始报告无 Available/Util%,只显示 used
                    lines.append(f"  {r.name:<30s} {r.used:>7d}")
        else:
            lines.append("  (未解析到 Block RAM 子表行 —— 设计可能未使用 BRAM)")

    return "\n".join(lines)


# ============================================================== #
#  按模块层级资源占用 (report_utilization -hierarchical)
# ============================================================== #


@dataclass(frozen=True)
class HierModuleUsage:
    """report_utilization -hierarchical 单行模块资源占用。"""

    instance: str
    module: str
    depth: int
    is_self: bool
    total_luts: int
    logic_luts: int
    lutrams: int
    srls: int
    ffs: int
    ramb36: int
    ramb18: int
    uram: int
    dsp: int
    path: str = ""

    @property
    def bram_tiles(self) -> float:
        return self.ramb36 + self.ramb18 * 0.5


@dataclass
class HierarchicalUtilizationReport:
    """完整的按模块层级资源占用报告。"""

    design: str = ""
    device: str = ""
    design_state: str = ""
    rows: list[HierModuleUsage] = field(default_factory=list)
    has_uram: bool = False
    parse_error: str = ""

    def to_dict(self, *, max_rows: int = 1200) -> dict:
        root = self.rows[0] if self.rows else None
        tot_lut = root.total_luts if root else 0
        tot_ff = root.ffs if root else 0
        tot_bram = root.bram_tiles if root else 0.0
        tot_uram = root.uram if root else 0
        tot_dsp = root.dsp if root else 0

        def _pct(val: float, denom: float) -> float:
            if denom <= 0:
                return 0.0
            return round((val / denom) * 100.0, 2)

        limit = max(1, int(max_rows))
        if len(self.rows) <= limit:
            capped = self.rows
        else:
            capped = _select_important_hier_rows(self.rows, limit)
        out_rows = [
            {
                "instance": r.instance,
                "module": r.module,
                "depth": r.depth,
                "path": r.path,
                "is_self": r.is_self,
                "lut": r.total_luts,
                "logic_lut": r.logic_luts,
                "lutram": r.lutrams,
                "srl": r.srls,
                "ff": r.ffs,
                "ramb36": r.ramb36,
                "ramb18": r.ramb18,
                "bram": r.bram_tiles,
                "uram": r.uram,
                "dsp": r.dsp,
                "lut_pct": _pct(r.total_luts, tot_lut),
                "ff_pct": _pct(r.ffs, tot_ff),
                "bram_pct": _pct(r.bram_tiles, tot_bram),
                "uram_pct": _pct(r.uram, tot_uram),
                "dsp_pct": _pct(r.dsp, tot_dsp),
            }
            for r in capped
        ]
        return {
            "design": self.design,
            "device": self.device,
            "design_state": self.design_state,
            "has_uram": self.has_uram,
            "total_rows": len(self.rows),
            "returned_rows": len(out_rows),
            "truncated": len(self.rows) > len(capped),
            "totals": {
                "lut": tot_lut,
                "ff": tot_ff,
                "ramb36": root.ramb36 if root else 0,
                "ramb18": root.ramb18 if root else 0,
                "bram": tot_bram,
                "uram": tot_uram,
                "dsp": tot_dsp,
            },
            "rows": out_rows,
            "parse_error": self.parse_error,
        }


def _hier_row_score(row: HierModuleUsage) -> float:
    """Weighted resource significance score for prioritizing tree nodes under truncation."""
    return (
        float(row.total_luts)
        + float(row.ffs) * 0.25
        + float(row.bram_tiles) * 200.0
        + float(row.uram) * 1000.0
        + float(row.dsp) * 150.0
    )


def _select_important_hier_rows(
    rows: list[HierModuleUsage],
    limit: int,
) -> list[HierModuleUsage]:
    """Depth- and importance-aware tree pruning that never drops top-level modules.

    Naive prefix slicing ``rows[:limit]`` fills the budget with deep leaves of the
    first large subtree (e.g. a Zynq Block Design) and drops every subsequent L1
    RTL module. This selector:
      1. Always retains root (depth 0) and ALL depth-1 top-level modules (100% chip coverage).
      2. Fills depth 2, depth 3, and then deeper nodes in descending resource-weight order,
         pulling in each kept node's ancestor chain so tree parent links stay intact.
      3. Re-emits kept rows in their original pre-order sequence.
    """
    n = len(rows)
    if n <= limit:
        return rows

    parent_of = [-1] * n
    stack: list[tuple[int, int]] = []
    for idx, row in enumerate(rows):
        d = row.depth
        if row.is_self:
            for sd, sidx in reversed(stack):
                if sd < d:
                    parent_of[idx] = sidx
                    break
        else:
            while stack and stack[-1][0] >= d:
                stack.pop()
            if stack:
                parent_of[idx] = stack[-1][1]
            stack.append((d, idx))

    selected: set[int] = set()

    def _missing_chain(idx: int) -> list[int]:
        chain: list[int] = []
        cur = idx
        while cur >= 0 and cur not in selected:
            chain.append(cur)
            cur = parent_of[cur]
        return chain

    # Tier 1: Always preserve root and ALL depth-1 modules (even if > limit, never hide L1).
    for idx, row in enumerate(rows):
        if row.depth <= 1:
            selected.update(_missing_chain(idx))

    # Tiers 2 & 3: Prioritize shallower levels (depth 2, then depth 3) by resource impact,
    # then fill remaining slots with highest-impact deeper hotspots.
    buckets: list[list[int]] = [[], [], []]
    for idx, row in enumerate(rows):
        if idx in selected:
            continue
        if row.depth == 2:
            buckets[0].append(idx)
        elif row.depth == 3:
            buckets[1].append(idx)
        else:
            buckets[2].append(idx)

    for bucket in buckets:
        if len(selected) >= limit:
            break
        bucket.sort(key=lambda i: (_hier_row_score(rows[i]), -i), reverse=True)
        for idx in bucket:
            if idx in selected:
                continue
            chain = _missing_chain(idx)
            if len(selected) + len(chain) <= limit:
                selected.update(chain)
                if len(selected) >= limit:
                    break

    return [rows[i] for i in sorted(selected)]


_RE_HIER_HDR_ROW = re.compile(r"^\|\s*Instance\s*\|\s*Module\s*\|", re.MULTILINE)
_RE_UTIL_META_DESIGN = re.compile(r"^\|\s*Design\s*:\s*(\S+)", re.MULTILINE)
_RE_UTIL_META_DEVICE = re.compile(r"^\|\s*Device\s*:\s*(\S+)", re.MULTILINE)
_RE_UTIL_META_STATE = re.compile(r"^\|\s*Design State\s*:\s*(.+?)\s*$", re.MULTILINE)


def is_hierarchical_utilization_text(raw_text: str) -> bool:
    """快速判断文本是否为 Vivado ``report_utilization -hierarchical`` 报告。"""
    if not raw_text:
        return False
    head = raw_text[:16384]
    if "Utilization by Hierarchy" in head:
        return True
    return bool(_RE_HIER_HDR_ROW.search(head))


def _parse_int_cell(raw: str) -> int:
    s = raw.strip()
    if not s or s == "-":
        return 0
    try:
        return int(s)
    except ValueError:
        try:
            return int(float(s))
        except ValueError:
            return 0


def parse_hierarchical_utilization(raw_text: str) -> HierarchicalUtilizationReport:
    """解析 Vivado ``report_utilization -hierarchical`` 文本为结构化模块层级树。"""
    head = raw_text[:4096]
    m_des = _RE_UTIL_META_DESIGN.search(head)
    m_dev = _RE_UTIL_META_DEVICE.search(head)
    m_st = _RE_UTIL_META_STATE.search(head)
    design = m_des.group(1).strip() if m_des else ""
    device = m_dev.group(1).strip() if m_dev else ""
    design_state = m_st.group(1).strip() if m_st else ""

    col_map: dict[str, int] | None = None
    has_uram = False
    base_indent: int | None = None
    stack: list[tuple[int, str]] = []
    rows: list[HierModuleUsage] = []

    def _find_col(lower_cells: list[str], candidates: tuple[str, ...]) -> int:
        for cand in candidates:
            for idx, cell in enumerate(lower_cells):
                if cell == cand:
                    return idx
        for cand in candidates:
            for idx, cell in enumerate(lower_cells):
                if cand in cell:
                    return idx
        return -1

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or not stripped.endswith("|"):
            continue
        raw_cells = stripped[1:-1].split("|")
        cells = [c.strip() for c in raw_cells]
        if len(cells) < 4:
            continue

        if cells[0].lower() == "instance" and cells[1].lower() == "module":
            low = [c.lower() for c in cells]
            col_map = {
                "module": 1,
                "total_luts": _find_col(low, ("total luts", "clb luts", "slice luts")),
                "logic_luts": _find_col(low, ("logic luts", "lut as logic")),
                "lutrams": _find_col(low, ("lutrams", "lut as memory")),
                "srls": _find_col(low, ("srls",)),
                "ffs": _find_col(low, ("ffs", "clb registers", "slice registers")),
                "ramb36": _find_col(low, ("ramb36", "block ram tile")),
                "ramb18": _find_col(low, ("ramb18",)),
                "uram": _find_col(low, ("uram", "ultraram")),
                "dsp": _find_col(low, ("dsp blocks", "dsp48 blocks", "dsp48", "dsps")),
            }
            has_uram = col_map["uram"] >= 0
            continue

        if col_map is None:
            continue

        raw_inst = raw_cells[0]
        inst = raw_inst.strip()
        if not inst or set(inst) <= {"-", "+"}:
            continue

        indent = len(raw_inst) - len(raw_inst.lstrip(" "))
        if base_indent is None:
            base_indent = indent
        depth = max(0, (indent - base_indent) // 2)
        is_self = inst.startswith("(") and inst.endswith(")")

        if is_self:
            parent_parts = [name for d, name in stack if d < depth]
            path = "/".join([*parent_parts, "(self)"]) if parent_parts else "(self)"
        else:
            while stack and stack[-1][0] >= depth:
                stack.pop()
            stack.append((depth, inst))
            path = "/".join(name for _, name in stack)

        def _val(key: str) -> int:
            idx = col_map[key]
            if idx < 0 or idx >= len(cells):
                return 0
            return _parse_int_cell(cells[idx])

        rows.append(
            HierModuleUsage(
                instance=inst,
                module=cells[1] if len(cells) > 1 else "",
                depth=depth,
                is_self=is_self,
                total_luts=_val("total_luts"),
                logic_luts=_val("logic_luts"),
                lutrams=_val("lutrams"),
                srls=_val("srls"),
                ffs=_val("ffs"),
                ramb36=_val("ramb36"),
                ramb18=_val("ramb18"),
                uram=_val("uram"),
                dsp=_val("dsp"),
                path=path,
            )
        )

    parse_error = ""
    if col_map is None:
        parse_error = (
            "未识别到 report_utilization -hierarchical 表格（缺少 | Instance | Module | 表头）。"
        )
    elif not rows:
        parse_error = "识别到层级资源表头，但未解析出任何模块行。"

    return HierarchicalUtilizationReport(
        design=design,
        device=device,
        design_state=design_state,
        rows=rows,
        has_uram=has_uram,
        parse_error=parse_error,
    )


def format_hierarchical_utilization(
    report: HierarchicalUtilizationReport,
    *,
    max_depth: int = 3,
    top_n: int = 40,
    sort_by: str = "tree",
    filter_keyword: str = "",
) -> str:
    """格式化按模块层级资源占用报告为紧凑文本表。"""
    if not report.rows:
        return f"[DEGRADED] {report.parse_error or '无层级资源占用数据。'}"

    root = report.rows[0]
    tot_lut = max(1, root.total_luts)
    kw = filter_keyword.strip().casefold()
    depth_lim = max(0, int(max_depth))

    lines: list[str] = ["=== 按模块资源占用（Utilization by Hierarchy）==="]
    meta = [
        p
        for p in (
            f"Design={report.design}" if report.design else "",
            f"Device={report.device}" if report.device else "",
            f"State={report.design_state}" if report.design_state else "",
        )
        if p
    ]
    if meta:
        lines.append("  " + "  |  ".join(meta))
    bram_tot = root.bram_tiles
    uram_part = f"  URAM={root.uram}" if report.has_uram else ""
    lines.append(
        f"  总计: LUT={root.total_luts} "
        f"(Logic={root.logic_luts}, LUTRAM={root.lutrams}, SRL={root.srls})"
        f"  FF={root.ffs}  BRAM={bram_tot:g} (36K={root.ramb36}, 18K={root.ramb18})"
        f"{uram_part}  DSP={root.dsp}"
    )

    filtered = [
        r
        for r in report.rows
        if r.depth <= depth_lim
        and (
            not kw
            or kw in r.instance.casefold()
            or kw in r.module.casefold()
            or kw in r.path.casefold()
        )
    ]

    sort_key = (sort_by or "tree").strip().lower()
    if sort_key == "lut":
        filtered.sort(key=lambda r: (r.total_luts, r.ffs), reverse=True)
    elif sort_key == "ff":
        filtered.sort(key=lambda r: (r.ffs, r.total_luts), reverse=True)
    elif sort_key == "bram":
        filtered.sort(key=lambda r: (r.bram_tiles, r.total_luts), reverse=True)
    elif sort_key == "dsp":
        filtered.sort(key=lambda r: (r.dsp, r.total_luts), reverse=True)
    elif sort_key == "uram":
        filtered.sort(key=lambda r: (r.uram, r.total_luts), reverse=True)

    shown = filtered[: max(1, int(top_n))]
    lines.append("")
    if report.has_uram:
        lines.append(
            f"{'Instance':<38s} {'Module':<24s} {'LUT':>8s} {'LUT%':>6s} "
            f"{'FF':>8s} {'BRAM':>6s} {'URAM':>5s} {'DSP':>5s}"
        )
        lines.append("-" * 107)
    else:
        lines.append(
            f"{'Instance':<38s} {'Module':<24s} {'LUT':>8s} {'LUT%':>6s} "
            f"{'FF':>8s} {'BRAM':>6s} {'DSP':>5s}"
        )
        lines.append("-" * 101)

    for r in shown:
        indent = "  " * r.depth if sort_key == "tree" else ""
        inst_disp = f"{indent}{r.instance}"
        if len(inst_disp) > 38:
            inst_disp = inst_disp[:35] + "..."
        mod_disp = r.module if len(r.module) <= 24 else r.module[:21] + "..."
        pct = (r.total_luts / tot_lut) * 100.0 if root.total_luts > 0 else 0.0
        bram_s = f"{r.bram_tiles:g}"
        if report.has_uram:
            lines.append(
                f"{inst_disp:<38s} {mod_disp:<24s} {r.total_luts:>8d} {pct:>5.1f}% "
                f"{r.ffs:>8d} {bram_s:>6s} {r.uram:>5d} {r.dsp:>5d}"
            )
        else:
            lines.append(
                f"{inst_disp:<38s} {mod_disp:<24s} {r.total_luts:>8d} {pct:>5.1f}% "
                f"{r.ffs:>8d} {bram_s:>6s} {r.dsp:>5d}"
            )

    if len(filtered) > len(shown):
        lines.append(
            f"  ... 共 {len(filtered)} 个模块（总表 {len(report.rows)} 行），"
            f"已展示前 {len(shown)} 行。"
        )
    return "\n".join(lines)

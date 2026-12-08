"""Vivado Block Design (.bd) 离线解析器。

纯 Python 模块，不启动 Vivado。解析 Vivado 2018.3+ 的 JSON 格式 ``.bd`` 文件，
毫秒级抽取器件、工具版本、IP/层级节点、CONFIG 参数、外部端口/接口端口、网线连接
与地址映射，避免为只读查询反复冷启动 ``vivado -mode batch``。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from typing import Any

_MAX_FILE_SIZE = 32 * 1024 * 1024  # 32 MB


@dataclass(frozen=True)
class BdComponent:
    """Block Design 中的单个 IP、RTL 模块引用或子层级节点。"""

    path: str
    name: str
    kind: str  # "ip" | "module_ref" | "hier"
    vlnv: str
    params: dict[str, str] = field(default_factory=dict)

    @property
    def param_count(self) -> int:
        return len(self.params)


@dataclass(frozen=True)
class BdPort:
    """外部标量/向量端口。"""

    name: str
    direction: str
    port_type: str = ""
    left: str = ""
    right: str = ""
    freq_hz: str = ""
    clk_domain: str = ""
    polarity: str = ""


@dataclass(frozen=True)
class BdInterfacePort:
    """外部接口端口（AXI/IIC/DDR/PCIe/GPIO 等）。"""

    name: str
    mode: str
    vlnv: str
    bus_def: str = ""


@dataclass(frozen=True)
class BdNet:
    """标量/向量网线或接口网线。"""

    name: str
    pins: tuple[str, ...]
    is_interface: bool = False


@dataclass(frozen=True)
class BdAddressSegment:
    """地址映射条目（Master Address Space -> Slave Address Block）。"""

    master: str
    space: str
    segment: str
    address_block: str
    offset: str
    range: str


@dataclass
class BdSummary:
    """离线解析的 Block Design 摘要。"""

    file_path: str = ""
    name: str = ""
    device: str = ""
    tool_version: str = ""
    validated: str = ""
    synth_flow_mode: str = ""
    boundary_crc: str = ""
    components: list[BdComponent] = field(default_factory=list)
    ports: list[BdPort] = field(default_factory=list)
    interface_ports: list[BdInterfacePort] = field(default_factory=list)
    nets: list[BdNet] = field(default_factory=list)
    interface_nets: list[BdNet] = field(default_factory=list)
    address_map: list[BdAddressSegment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "name": self.name,
            "device": self.device,
            "tool_version": self.tool_version,
            "validated": self.validated,
            "synth_flow_mode": self.synth_flow_mode,
            "boundary_crc": self.boundary_crc,
            "components": [
                {
                    "path": c.path,
                    "name": c.name,
                    "kind": c.kind,
                    "vlnv": c.vlnv,
                    "param_count": c.param_count,
                    "params": c.params,
                }
                for c in self.components
            ],
            "ports": [asdict(p) for p in self.ports],
            "interface_ports": [asdict(p) for p in self.interface_ports],
            "nets": [asdict(n) for n in self.nets],
            "interface_nets": [asdict(n) for n in self.interface_nets],
            "address_map": [asdict(a) for a in self.address_map],
        }


def _extract_params(raw_params: Any) -> dict[str, str]:
    if not isinstance(raw_params, dict):
        return {}
    out: dict[str, str] = {}
    for key, val in raw_params.items():
        if isinstance(val, dict):
            raw_v = val.get("value", "")
            out[str(key)] = "" if raw_v is None else str(raw_v)
        elif val is not None:
            out[str(key)] = str(val)
    return out


def _walk_components(
    raw_components: Any,
    prefix: str,
    components_out: list[BdComponent],
    nets_out: list[BdNet],
    inets_out: list[BdNet],
) -> None:
    if not isinstance(raw_components, dict):
        return
    for name, node in raw_components.items():
        if not isinstance(node, dict):
            continue
        inst_path = f"{prefix}/{name}" if prefix else f"/{name}"
        if node.get("type") == "hier" or (
            isinstance(node.get("components"), dict) and "vlnv" not in node
        ):
            components_out.append(
                BdComponent(
                    path=inst_path,
                    name=str(name),
                    kind="hier",
                    vlnv="hier",
                    params=_extract_params(node.get("parameters")),
                )
            )
            _walk_components(
                node.get("components"), inst_path, components_out, nets_out, inets_out
            )
            _collect_nets(node.get("nets"), inst_path, nets_out, is_interface=False)
            _collect_nets(
                node.get("interface_nets"), inst_path, inets_out, is_interface=True
            )
            continue

        ref_info = node.get("reference_info")
        if isinstance(ref_info, dict) and ref_info.get("ref_name"):
            kind = "module_ref"
            vlnv = f"module_ref:{ref_info.get('ref_name')}"
        else:
            kind = "ip"
            vlnv = str(node.get("vlnv", "") or "")
        components_out.append(
            BdComponent(
                path=inst_path,
                name=str(name),
                kind=kind,
                vlnv=vlnv,
                params=_extract_params(node.get("parameters")),
            )
        )


def _collect_nets(
    raw_nets: Any,
    prefix: str,
    target: list[BdNet],
    *,
    is_interface: bool,
) -> None:
    if not isinstance(raw_nets, dict):
        return
    key = "interface_ports" if is_interface else "ports"
    for net_name, body in raw_nets.items():
        if not isinstance(body, dict):
            continue
        pins_raw = body.get(key)
        pins = tuple(str(p) for p in pins_raw) if isinstance(pins_raw, list) else ()
        full_name = f"{prefix}/{net_name}" if prefix else str(net_name)
        target.append(BdNet(name=full_name, pins=pins, is_interface=is_interface))


def _parse_ports(raw_ports: Any) -> list[BdPort]:
    if not isinstance(raw_ports, dict):
        return []
    out: list[BdPort] = []
    for name, body in raw_ports.items():
        if not isinstance(body, dict):
            continue
        params = _extract_params(body.get("parameters"))
        out.append(
            BdPort(
                name=str(name),
                direction=str(body.get("direction", "")),
                port_type=str(body.get("type", "")),
                left=str(body.get("left", "")),
                right=str(body.get("right", "")),
                freq_hz=params.get("FREQ_HZ", ""),
                clk_domain=params.get("CLK_DOMAIN", ""),
                polarity=params.get("POLARITY", ""),
            )
        )
    return out


def _parse_interface_ports(raw_iports: Any) -> list[BdInterfacePort]:
    if not isinstance(raw_iports, dict):
        return []
    out: list[BdInterfacePort] = []
    for name, body in raw_iports.items():
        if not isinstance(body, dict):
            continue
        out.append(
            BdInterfacePort(
                name=str(name),
                mode=str(body.get("mode", "")),
                vlnv=str(body.get("vlnv", "")),
                bus_def=str(body.get("vlnv_bus_definition", "")),
            )
        )
    return out


def _parse_addressing(raw_addr: Any) -> list[BdAddressSegment]:
    if not isinstance(raw_addr, dict):
        return []
    out: list[BdAddressSegment] = []
    for master, master_body in raw_addr.items():
        if not isinstance(master_body, dict):
            continue
        spaces = master_body.get("address_spaces")
        if not isinstance(spaces, dict):
            continue
        for space_name, space_body in spaces.items():
            if not isinstance(space_body, dict):
                continue
            segs = space_body.get("segments")
            if not isinstance(segs, dict):
                continue
            for seg_name, seg_body in segs.items():
                if not isinstance(seg_body, dict):
                    continue
                out.append(
                    BdAddressSegment(
                        master=str(master),
                        space=str(space_name),
                        segment=str(seg_name),
                        address_block=str(seg_body.get("address_block", "")),
                        offset=str(seg_body.get("offset", "")),
                        range=str(seg_body.get("range", "")),
                    )
                )
    return out


def parse_bd(file_path: str) -> BdSummary:
    """离线解析 Vivado 2018.3+ JSON 格式 ``.bd`` 文件。"""
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"BD 文件不存在: {file_path}")
    if not file_path.lower().endswith(".bd"):
        raise ValueError(f"文件扩展名不是 .bd: {file_path}")
    file_size = os.path.getsize(file_path)
    if file_size > _MAX_FILE_SIZE:
        raise ValueError(
            f"BD 文件过大 ({file_size / 1024 / 1024:.1f}MB)，"
            f"上限 {_MAX_FILE_SIZE / 1024 / 1024:.0f}MB"
        )

    with open(file_path, "rb") as fh:
        raw_text = fh.read().decode("utf-8-sig", errors="replace")

    stripped = raw_text.lstrip()
    if stripped.startswith("<"):
        raise ValueError(
            "该 .bd 文件疑似旧版 Vivado XML 格式（2018.2 及更早），"
            "离线 JSON 解析器仅支持 Vivado 2018.3+ JSON .bd，请在活会话中查看。"
        )
    try:
        doc = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"BD JSON 解析失败: {exc}") from exc

    design = doc.get("design") if isinstance(doc, dict) else None
    if not isinstance(design, dict):
        raise ValueError("BD 文件缺少顶层 design 对象，非标准 Vivado Block Design。")

    info = design.get("design_info")
    if not isinstance(info, dict):
        info = {}

    summary = BdSummary(
        file_path=file_path.replace("\\", "/"),
        name=str(info.get("name", "")),
        device=str(info.get("device", "")),
        tool_version=str(info.get("tool_version", "")),
        validated=str(info.get("validated", "")),
        synth_flow_mode=str(info.get("synth_flow_mode", "")),
        boundary_crc=str(info.get("boundary_crc", "")),
    )
    _walk_components(
        design.get("components"), "", summary.components, summary.nets, summary.interface_nets
    )
    _collect_nets(design.get("nets"), "", summary.nets, is_interface=False)
    _collect_nets(design.get("interface_nets"), "", summary.interface_nets, is_interface=True)
    summary.ports = _parse_ports(design.get("ports"))
    summary.interface_ports = _parse_interface_ports(design.get("interface_ports"))
    summary.address_map = _parse_addressing(design.get("addressing"))
    return summary


def _split_keywords(filter_keyword: str) -> list[str]:
    if not filter_keyword or not filter_keyword.strip():
        return []
    return [tok.strip().casefold() for tok in filter_keyword.split(",") if tok.strip()]


def _matches_any(text: str, keywords: list[str]) -> bool:
    if not keywords:
        return True
    low = text.casefold()
    return any(kw in low for kw in keywords)


def _match_components(components: list[BdComponent], cell: str) -> list[BdComponent]:
    if not cell or not cell.strip():
        return list(components)
    needle = cell.strip().lstrip("/").casefold()
    exact = [
        c
        for c in components
        if c.name.casefold() == needle or c.path.lstrip("/").casefold() == needle
    ]
    if exact:
        return exact
    return [
        c
        for c in components
        if needle in c.name.casefold()
        or needle in c.path.casefold()
        or needle in c.vlnv.casefold()
    ]


def format_bd(
    summary: BdSummary,
    *,
    section: str = "summary",
    cell: str = "",
    filter_keyword: str = "",
    max_params: int = 60,
) -> str:
    """将 BdSummary 格式化为紧凑中文摘要（按 section/cell/filter_keyword 按需过滤）。"""
    sec = (section or "summary").strip().lower()
    if sec not in {"summary", "params", "nets", "address", "all"}:
        raise ValueError(
            f"无效 section={section!r}；可选: summary | params | nets | address | all"
        )
    limit = max(1, min(int(max_params), 500))
    keywords = _split_keywords(filter_keyword)
    matched_comps = _match_components(summary.components, cell)

    lines: list[str] = ["=== Block Design 信息（离线解析 .bd，零 Vivado 启动）==="]
    lines.append(f"  文件:   {summary.file_path}")
    lines.append(
        f"  设计名: {summary.name or '(未知)'}  "
        f"器件: {summary.device or '(未知)'}  "
        f"Vivado: {summary.tool_version or '(未知)'}"
    )
    lines.append(
        f"  状态:   validated={summary.validated or '?'}  "
        f"flow={summary.synth_flow_mode or '?'}  "
        f"IP/节点={len(summary.components)}  "
        f"端口={len(summary.ports)}+{len(summary.interface_ports)}intf  "
        f"网线={len(summary.nets)}+{len(summary.interface_nets)}intf  "
        f"地址段={len(summary.address_map)}"
    )

    show_params = sec in {"params", "all"} or (
        sec == "summary" and (bool(cell.strip()) or bool(keywords))
    )
    show_overview = sec in {"summary", "all"} and not show_params
    show_address = sec in {"summary", "address", "all"} and (
        sec != "summary" or not (bool(cell.strip()) or bool(keywords))
    )
    show_nets = sec in {"nets", "all"}

    if show_overview:
        lines.append("")
        lines.append(f"IP / 节点清单({len(summary.components)} 个):")
        for c in summary.components[:60]:
            tag = f" [{c.kind}]" if c.kind != "ip" else ""
            lines.append(f"  {c.path}  {c.vlnv}  (params={c.param_count}){tag}")
        if len(summary.components) > 60:
            lines.append(f"  ... 还有 {len(summary.components) - 60} 个节点")

        lines.append("")
        lines.append(
            f"外部端口({len(summary.ports)} 标量/向量, {len(summary.interface_ports)} 接口):"
        )
        for p in summary.ports[:40]:
            width = f"[{p.left}:{p.right}]" if p.left or p.right else ""
            meta = []
            if p.port_type:
                meta.append(p.port_type)
            if p.freq_hz:
                meta.append(f"{p.freq_hz}Hz")
            if p.polarity:
                meta.append(p.polarity)
            extra = f" ({', '.join(meta)})" if meta else ""
            lines.append(f"  {p.direction or '?':2s} {p.name}{width}{extra}")
        if len(summary.ports) > 40:
            lines.append(f"  ... 还有 {len(summary.ports) - 40} 个外部端口")
        for ip in summary.interface_ports[:25]:
            lines.append(f"  [INTF {ip.mode}] {ip.name} ({ip.vlnv})")
        if len(summary.interface_ports) > 25:
            lines.append(f"  ... 还有 {len(summary.interface_ports) - 25} 个接口端口")

    if show_address:
        lines.append("")
        cell_fold = cell.strip().casefold()
        addr_rows = [
            a
            for a in summary.address_map
            if (not cell_fold or cell_fold in (a.master + a.address_block).casefold())
            and _matches_any(
                f"{a.master} {a.space} {a.segment} {a.address_block} {a.offset}", keywords
            )
        ]
        lines.append(f"地址映射({len(addr_rows)} 条):")
        if addr_rows:
            for a in addr_rows[:60]:
                lines.append(
                    f"  {a.master}/{a.space} -> {a.address_block}  "
                    f"offset={a.offset} range={a.range}"
                )
            if len(addr_rows) > 60:
                lines.append(f"  ... 还有 {len(addr_rows) - 60} 条地址映射")
        else:
            lines.append("  (无匹配地址映射)")

    if show_params:
        lines.append("")
        filt_note = f" cell={cell!r}" if cell.strip() else ""
        kw_note = f" filter={filter_keyword!r}" if filter_keyword.strip() else ""
        lines.append(f"节点参数明细({len(matched_comps)} 个匹配节点{filt_note}{kw_note}):")
        if not matched_comps:
            lines.append("  (未找到匹配的节点；先用 section='summary' 查看全部节点名)")
        else:
            emitted = 0
            truncated_total = 0
            for c in matched_comps:
                items = [
                    (k, v)
                    for k, v in c.params.items()
                    if _matches_any(f"{k}={v}", keywords)
                ]
                if keywords and not items:
                    continue
                lines.append(f"  [{c.path}] {c.vlnv} (匹配 {len(items)}/{c.param_count} 项):")
                for k, v in items:
                    if emitted >= limit:
                        truncated_total += 1
                        continue
                    v_disp = v if len(v) <= 120 else v[:117] + "..."
                    lines.append(f"    {k} = {v_disp}")
                    emitted += 1
            if truncated_total > 0:
                lines.append(
                    f"  ... 已截断其余 {truncated_total} 条参数"
                    "（可用 filter_keyword 或增大 max_params 精查）"
                )
            elif emitted == 0:
                lines.append("  (无匹配参数；可放宽 filter_keyword 或更换节点名)")

    if show_nets:
        lines.append("")
        cell_low = cell.strip().lstrip("/").casefold()

        def _net_match(n: BdNet) -> bool:
            hay = n.name + " " + " ".join(n.pins)
            if cell_low and cell_low not in hay.casefold():
                return False
            return _matches_any(hay, keywords)

        matched_nets = [n for n in summary.nets if _net_match(n)]
        matched_inets = [n for n in summary.interface_nets if _net_match(n)]
        lines.append(
            f"网线连接(标量/向量 {len(matched_nets)} 条, 接口 {len(matched_inets)} 条):"
        )
        for n in matched_nets[:60]:
            lines.append(f"  {n.name}: {', '.join(n.pins)}")
        if len(matched_nets) > 60:
            lines.append(f"  ... 还有 {len(matched_nets) - 60} 条标量网线")
        for n in matched_inets[:40]:
            lines.append(f"  [INTF] {n.name}: {', '.join(n.pins)}")
        if len(matched_inets) > 40:
            lines.append(f"  ... 还有 {len(matched_inets) - 40} 条接口网线")

    if show_overview:
        lines.append("")
        lines.append(
            "提示: 精查某 IP 参数或网线请传 cell='<节点名>' 与 filter_keyword='PL,EMIO' "
            "或 section='params'|'nets'|'address'，无需启动 Vivado。"
        )
    return "\n".join(lines)

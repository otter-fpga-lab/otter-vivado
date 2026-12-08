"""IP-agnostic Vivado IP/BD parameter discovery, safe configuration & readback verification.

Architecture & error-classification / readback-verification / inert-enabler
techniques are adapted from AMD's MIT-licensed ``ross-ai-assistant``
(``skills/vivado-ip-configurator/lib/ipcfg.tcl``), re-engineered for:
  - Cross-version compatibility across Vivado 2018.3 / 2020.2 / 2022.1 / 2023.2 / 2024.2+
    (pure Tcl 8.5+ safe, zero 2026.1-only commands, zero Python-in-Tcl subprocesses).
  - Unified support for BOTH standalone managed IP (``.xci`` via ``create_ip``/``get_ips``)
    AND Block Design IP cells (``.bd`` via ``create_bd_cell``/``get_bd_cells``).
  - Zero workspace pollution (throwaway discovery IPs live in ``%LOCALAPPDATA%`` scratch
    and are always cleaned up).
"""

from __future__ import annotations

import difflib
import math
import re
from pathlib import Path
from typing import Any

from vivado_mcp.project_layout import user_cache_root
from vivado_mcp.vivado.tcl_utils import tcl_quote, to_tcl_path

_SAFE_INSTANCE_RE = re.compile(r"^(?!/\.\.|.*\.\.)[a-zA-Z0-9_./:\-]{1,128}$")
_SAFE_VLNV_HINT_RE = re.compile(r"^[a-zA-Z0-9_.:/*\-]{1,128}$")
_SAFE_VLNV_STRICT_RE = re.compile(r"^[a-zA-Z0-9_.:/\-]{1,128}$")
_SAFE_CONFIG_KEY_RE = re.compile(r"^CONFIG\.[A-Za-z0-9_.\-]{1,120}$")
_SAFE_KEYWORD_RE = re.compile(r"^[a-zA-Z0-9_.,\s:\-*]{0,120}$")

_NUM = r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?"
_RE_RANGE_TO = re.compile(
    rf"(?:valid\s+(?:values?|range)\s*(?:are|is)?\s*[-:]?\s*|"
    rf"(?:in\s+(?:the\s+)?)?range\s*(?:is|of)?\s*[-:]?\s*|between\s+)"
    rf"({_NUM})\s+(?:to|and)\s+({_NUM})",
    re.IGNORECASE,
)
_RE_RANGE_PAIR = re.compile(
    rf"(?:range|valid\s+values?)[^(\[\n]{{0,60}}[\(\[]\s*"
    rf"({_NUM})\s*(?:,|\s+[-–]\s+)\s*({_NUM})\s*[\)\]]",
    re.IGNORECASE,
)
_RE_DEP_PARAM = re.compile(
    r"IP_Flow 19-3478\]\s*Validation failed for parameter '([^'(]*)\((\w+)\)'"
    r"\s+with current value '([^']*)'",
    re.IGNORECASE,
)
_RE_SILENT_IGNORE = re.compile(
    r"(?:BD 41-721|BD 41-1276|IP_Flow 19-7090|IP_Flow 19-3374|"
    r"disabled parameter[^\n]*ignored|"
    r"parameter[^\n]*is disabled[^\n]*ignored|ignoring[^\n]*disabled)",
    re.IGNORECASE,
)
_RE_VIVADO_REAL_ERR = re.compile(
    r"^ERROR:\s*\[(?!Common 17-39\b)[^\]]+\].*",
    re.IGNORECASE,
)


def validate_ip_or_cell_name(name: str, param_name: str = "name") -> str:
    clean = str(name or "").strip()
    if not clean or clean.startswith("-") or not _SAFE_INSTANCE_RE.match(clean):
        raise ValueError(
            f"参数 '{param_name}' 含非法字符: {name!r}。"
            "仅允许字母、数字、下划线、点、冒号、连字符与 BD 层级斜杠 '/'（禁止 '..'）。"
        )
    return clean


def validate_vlnv_hint(vlnv: str, *, allow_glob: bool = True) -> str:
    clean = str(vlnv or "").strip()
    pattern = _SAFE_VLNV_HINT_RE if allow_glob else _SAFE_VLNV_STRICT_RE
    if not clean or clean.startswith("-") or not pattern.match(clean):
        raise ValueError(
            f"参数 'vlnv' 含非法字符: {vlnv!r}。"
            "示例: 'clk_wiz'、'xilinx.com:ip:clk_wiz'、'xilinx.com:ip:clk_wiz:6.0'"
            + (" 或通配 '*clk*wiz*'" if allow_glob else "")
        )
    return clean


def normalize_config_dict(config: dict[str, Any] | None) -> dict[str, str]:
    """Normalize user config dict keys to ``CONFIG.<KEY>`` and values to Tcl-safe strings."""
    if not config:
        return {}
    if not isinstance(config, dict):
        raise ValueError(
            "config 必须是字典（例如 {'PRIM_IN_FREQ': '200.000', 'USE_RESET': true}）。"
        )
    out: dict[str, str] = {}
    for raw_k, raw_v in config.items():
        if not isinstance(raw_k, str) or not raw_k.strip():
            raise ValueError(f"config 参数名必须为非空字符串: {raw_k!r}")
        k = raw_k.strip()
        if k.upper().startswith("CONFIG."):
            k = "CONFIG." + k[7:]
        else:
            k = "CONFIG." + k
        if not _SAFE_CONFIG_KEY_RE.match(k):
            raise ValueError(
                f"config 参数名 '{raw_k}' 含非法字符；仅允许字母、数字、下划线、点与连字符。"
            )
        if raw_v is None:
            raise ValueError(f"config 参数 '{k}' 的值不能为 null。")
        if isinstance(raw_v, bool):
            val_str = "true" if raw_v else "false"
        elif isinstance(raw_v, (int, float)):
            if isinstance(raw_v, float) and not math.isfinite(raw_v):
                raise ValueError(f"config 参数 '{k}' 的数值无效: {raw_v!r}")
            val_str = str(raw_v)
        elif isinstance(raw_v, str):
            if any(ch in raw_v for ch in ("\x00", "\r", "\n")):
                raise ValueError(f"config 参数 '{k}' 的值不能包含换行或空字符。")
            val_str = raw_v
        else:
            raise ValueError(
                f"config 参数 '{k}' 仅支持字符串、布尔或数字值（收到 {type(raw_v).__name__}）。"
            )
        out[k] = val_str
    return out


def _tcl_list_expr(items: list[str]) -> str:
    if not items:
        return "{}"
    return "[list " + " ".join(tcl_quote(item) for item in items) + "]"


def _tcl_dict_list_expr(cfg: dict[str, str]) -> str:
    flat: list[str] = []
    for k, v in cfg.items():
        flat.append(k)
        flat.append(v)
    return _tcl_list_expr(flat)


def _norm_val(val: str) -> str:
    """Normalize a Vivado CONFIG value for semantic equality comparison."""
    s = str(val or "").strip()
    low = s.lower()
    if low in {"true", "yes", "on"}:
        return "true"
    if low in {"false", "no", "off"}:
        return "false"
    try:
        num = float(s)
        if math.isfinite(num):
            if num == 0.0:
                return "0"
            # Normalize e.g. "100.000" and "100" to identical representation
            return f"{num:.9g}"
    except ValueError:
        pass
    return low


def _is_bool_pair(a: str, b: str) -> bool:
    t_set = {"true", "1", "yes", "on"}
    f_set = {"false", "0", "no", "off"}
    la, lb = a.strip().lower(), b.strip().lower()
    return (la in t_set and lb in t_set) or (la in f_set and lb in f_set)


def classify_param_readback(want: str, base: str, actual: str) -> str:
    """Classify post-apply readback: ``EXACT`` | ``NEAREST`` | ``REVERTED``."""
    nw = _norm_val(want)
    na = _norm_val(actual)
    if nw == na or _is_bool_pair(want, actual):
        return "EXACT"
    # Numeric proximity check (e.g. MMCM/PLL snapping 148.5 MHz -> 148.4375 MHz)
    try:
        fw = float(str(want).strip())
        fa = float(str(actual).strip())
        if math.isfinite(fw) and math.isfinite(fa):
            diff = abs(fa - fw)
            denom = abs(fw) if abs(fw) > 0 else 1.0
            if diff <= 0.5 or (diff / denom) <= 0.02:
                # Only report NEAREST if it actually moved away from base or base was absent
                nb = _norm_val(base)
                if nb != na or nb == "":
                    return "NEAREST"
    except ValueError:
        pass
    return "REVERTED"


def parse_vivado_range_hint(text: str) -> tuple[str, str] | None:
    """Extract numeric legal ``(lo, hi)`` bounds from Vivado range errors."""
    m = _RE_RANGE_TO.search(text)
    if m:
        return (m.group(1), m.group(2))
    m2 = _RE_RANGE_PAIR.search(text)
    if m2:
        return (m2.group(1), m2.group(2))
    return None


def classify_apply_error(error_text: str, console_text: str = "") -> tuple[str, dict[str, Any]]:
    """Classify a Vivado ``set_property`` failure with actionable hints."""
    combined = f"{error_text}\n{console_text}".strip()
    low = combined.lower()
    extra: dict[str, Any] = {}

    deps: list[str] = []
    for m in _RE_DEP_PARAM.finditer(combined):
        deps.append(f"CONFIG.{m.group(2)} (current='{m.group(3)}')")
    if deps:
        extra["dependent_params"] = list(dict.fromkeys(deps))
        return "DEPENDENT_PARAM", extra

    rng = parse_vivado_range_hint(combined)
    if rng is not None:
        extra["range_hint"] = {"min": rng[0], "max": rng[1]}

    if "does not exist" in low or "invalid property" in low or "unknown property" in low:
        return "PARAM_NOT_FOUND", extra
    if "out of the range" in low or "out of range" in low or rng is not None:
        return "VALUE_OUT_OF_RANGE", extra
    if (
        "ip_flow 19-3460" in low
        or "ip_flow 19-3461" in low
        or "validation failed on parameter" in low
    ):
        return "VALUE_OUT_OF_RANGE", extra
    if "read-only" in low or "read only" in low:
        return "READ_ONLY", extra
    if "disabled" in low:
        return "PARAM_DISABLED", extra
    if "not supported" in low or "bd 5-683" in low:
        return "NOT_SUPPORTED", extra
    return "UNKNOWN", extra


def _extract_real_apply_error(apply_err: str, console_text: str) -> str:
    """Replace generic ``[Common 17-39]`` wrapper with the concrete Vivado error line."""
    if "Common 17-39" not in apply_err:
        return apply_err
    real_lines: list[str] = []
    for raw in (console_text or "").splitlines():
        line = raw.strip()
        if line.startswith("VMCP_IPC_MSG:"):
            line = line[len("VMCP_IPC_MSG:") :].strip()
        if _RE_VIVADO_REAL_ERR.match(line):
            real_lines.append(line)
    if real_lines:
        # Preserve multi-line continuation if immediately followed by non-marker text
        return " | ".join(dict.fromkeys(real_lines[-3:]))
    return apply_err


def extract_silent_ignore_warnings(output: str) -> list[str]:
    """Scan Vivado console output for non-fatal disabled/ignored parameter warnings."""
    hits: list[str] = []
    seen: set[str] = set()
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _RE_SILENT_IGNORE.search(line):
            norm = line[:260]
            if norm not in seen:
                seen.add(norm)
                hits.append(norm)
    return hits[:10]


def suggest_similar_params(
    missing_key: str, available_keys: list[str], limit: int = 5
) -> list[str]:
    """Find closest valid ``CONFIG.*`` names for a misspelled key."""
    target = missing_key.upper().removeprefix("CONFIG.")
    if not available_keys:
        return []
    by_upper = {k.upper().removeprefix("CONFIG."): k for k in available_keys}
    # 1. Exact substring containment first
    tokens = [t for t in re.split(r"[_\-.]+", target) if len(t) >= 2]
    scored: list[tuple[int, str]] = []
    for leaf_u, full_k in by_upper.items():
        if target in leaf_u or leaf_u in target:
            scored.append((100, full_k))
        elif tokens:
            hits = sum(1 for tok in tokens if tok in leaf_u)
            if hits > 0:
                scored.append((hits * 10, full_k))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = [k for _, k in scored[:limit]]
    if len(out) < limit:
        close = difflib.get_close_matches(target, list(by_upper.keys()), n=limit, cutoff=0.45)
        for c in close:
            full_k = by_upper[c]
            if full_k not in out:
                out.append(full_k)
    return out[:limit]


def _scratch_discovery_dir() -> str:
    d = user_cache_root() / "ipcfg_scratch"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def parse_keywords(filter_keyword: str) -> list[str]:
    raw = str(filter_keyword or "").strip()
    if not raw:
        return []
    if not _SAFE_KEYWORD_RE.match(raw):
        raise ValueError(f"filter_keyword 含非法字符: {filter_keyword!r}")
    return [tok.strip().lower() for tok in re.split(r"[,;\s]+", raw) if tok.strip()]


# --------------------------------------------------------------------------- #
#  1. discover_ip_params Tcl builder & parser (Tcl 8.5+ safe)
# --------------------------------------------------------------------------- #

_TCL_RESOLVE_VLNV_PROC = r"""
proc __vmcp_resolve_vlnv {hint part} {
    set h [string trim $hint]
    set exact [list]
    if {[string match {*[*?]*} $h]} {
        set exact [lsort -dictionary [get_ipdefs -quiet -all $h]]
        if {[llength $exact] == 0} {
            set exact [lsort -dictionary [get_ipdefs -quiet -all "*:${h}:*"]]
        }
    } elseif {[llength [split $h :]] >= 4} {
        set exact [lsort -dictionary [get_ipdefs -quiet -all $h]]
    } elseif {[llength [split $h :]] == 3} {
        set exact [lsort -dictionary [get_ipdefs -quiet -all "${h}:*"]]
    } else {
        set exact [lsort -dictionary [get_ipdefs -quiet -all "*:${h}:*"]]
    }
    if {[llength $exact] > 0} {
        # Prefer latest version supported on current part when multiple versions exist
        set chosen ""
        if {$part ne ""} {
            foreach d $exact {
                set sp ""
                catch {set sp [get_property -quiet SUPPORTED_PARTS $d]}
                if {[llength $sp] == 0 || [lsearch -exact $sp $part] >= 0} {
                    set chosen $d
                }
            }
        }
        if {$chosen eq ""} { set chosen [lindex $exact end] }
        set sp ""
        catch {set sp [get_property -quiet SUPPORTED_PARTS $chosen]}
        set disp ""
        catch {set disp [get_property -quiet DISPLAY_NAME $chosen]}
        set avail "UNKNOWN"
        if {[llength $sp] > 0 && $part ne ""} {
            if {[lsearch -exact $sp $part] >= 0} {
                set avail "AVAILABLE"
            } else {
                set avail "WRONG_PART"
            }
        } elseif {$part ne "" && [llength $sp] == 0} {
            set avail "UNKNOWN"
        }
        return [list "RESOLVED" $chosen $avail $disp $exact]
    }
    set cands [list]
    set low_h [string tolower $h]
    foreach d [lsort -dictionary [get_ipdefs -quiet -all *]] {
        set nm [string tolower [lindex [split $d :] 2]]
        if {[string first $low_h $nm] >= 0} {
            lappend cands $d
            if {[llength $cands] >= 15} { break }
        }
    }
    return [list "ABSENT" "" "ABSENT" "" $cands]
}
"""


def build_discover_ip_tcl(
    *,
    vlnv: str = "",
    instance_name: str = "",
    target: str = "auto",
    filter_keyword: str = "",
    list_params: bool = True,
    scratch_dir: str | None = None,
) -> str:
    """Build a Tcl 8.5+ script to inspect catalog VLNV availability & ``CONFIG.*`` params."""
    if not vlnv and not instance_name:
        raise ValueError(
            "必须传入 vlnv（如 'clk_wiz'）或 instance_name（已有 IP / BD cell 名称）。"
        )
    clean_vlnv = validate_vlnv_hint(vlnv, allow_glob=True) if vlnv else ""
    clean_inst = validate_ip_or_cell_name(instance_name, "instance_name") if instance_name else ""
    keywords = parse_keywords(filter_keyword)
    if target not in {"auto", "ip", "bd"}:
        raise ValueError("target 仅支持 'auto'、'ip' 或 'bd'。")
    sdir = scratch_dir if scratch_dir is not None else _scratch_discovery_dir()

    lines = [
        _TCL_RESOLVE_VLNV_PROC.strip(),
        'set __part ""',
        'catch {set __part [get_property PART [current_project]]}',
        'puts "VMCP_IPD:part=$__part"',
        f"set __target {tcl_quote(target)}",
        f"set __inst {tcl_quote(clean_inst)}",
        f"set __vlnv_hint {tcl_quote(clean_vlnv)}",
        f"set __list_params {1 if list_params else 0}",
        f"set __scratch_dir {to_tcl_path(sdir)}",
        f"set __kws {_tcl_list_expr(keywords)}",
        r"""
proc __vmcp_dump_obj_params {obj kws} {
    set props [lsort [list_property $obj]]
    set total 0
    foreach p $props {
        if {![string match "CONFIG.*" $p]} { continue }
        if {[string match "*.VALUE_SRC" $p]} { continue }
        incr total
        set match_ok 1
        if {[llength $kws] > 0} {
            set match_ok 0
            set lp [string tolower $p]
            foreach kw $kws {
                if {[string first $kw $lp] >= 0} {
                    set match_ok 1
                    break
                }
            }
        }
        if {$match_ok} {
            set v ""
            catch {set v [get_property $p $obj]}
            set v [string map {"\r" " " "\n" " "} $v]
            set src ""
            catch {set src [get_property "${p}.VALUE_SRC" $obj]}
            puts "VMCP_IPD_PARAM:$p|$v|$src"
        }
    }
    puts "VMCP_IPD:total_params=$total"
}

if {$__inst ne ""} {
    set __obj ""
    set __kind ""
    if {$__target eq "bd" || $__target eq "auto"} {
        if {[llength [get_bd_designs -quiet]] > 0} {
            set __c [list]
            catch {set __c [get_bd_cells -quiet $__inst]}
            if {[llength $__c] == 1} {
                set __obj [lindex $__c 0]
                set __kind "bd"
            }
        }
    }
    if {$__obj eq "" && ($__target eq "ip" || $__target eq "auto")} {
        set __i [list]
        catch {set __i [get_ips -quiet $__inst]}
        if {[llength $__i] == 1} {
            set __obj [lindex $__i 0]
            set __kind "ip"
        }
    }
    if {$__obj eq ""} {
        puts "VMCP_IPD_ERR:NOT_FOUND|$__inst"
    } else {
        set __v ""
        catch {set __v [get_property -quiet VLNV $__obj]}
        if {$__v eq ""} { catch {set __v [get_property -quiet IPDEF $__obj]} }
        puts "VMCP_IPD:mode=instance"
        puts "VMCP_IPD:target_kind=$__kind"
        puts "VMCP_IPD:name=$__inst"
        puts "VMCP_IPD:vlnv=$__v"
        puts "VMCP_IPD:availability=EXISTING"
        if {$__list_params} {
            __vmcp_dump_obj_params $__obj $__kws
        }
    }
} else {
    lassign [__vmcp_resolve_vlnv $__vlnv_hint $__part] __rstat __rvlnv __ravail __rdisp __rcands
    puts "VMCP_IPD:mode=catalog"
    puts "VMCP_IPD:vlnv=$__rvlnv"
    puts "VMCP_IPD:availability=$__ravail"
    puts "VMCP_IPD:display_name=$__rdisp"
    foreach __cd [lrange $__rcands 0 14] {
        set __csp ""
        catch {set __csp [get_property -quiet SUPPORTED_PARTS $__cd]}
        set __ca "UNKNOWN"
        if {[llength $__csp] > 0 && $__part ne ""} {
            set __ca [expr {[lsearch -exact $__csp $__part] >= 0 ? "AVAILABLE" : "WRONG_PART"}]
        }
        set __cdi ""
        catch {set __cdi [get_property -quiet DISPLAY_NAME $__cd]}
        puts "VMCP_IPD_CAND:$__cd|$__ca|$__cdi"
    }
    if {$__rstat eq "ABSENT"} {
        puts "VMCP_IPD_ERR:ABSENT|$__vlnv_hint"
    } elseif {$__ravail eq "WRONG_PART"} {
        puts "VMCP_IPD_ERR:WRONG_PART|$__rvlnv|$__part"
    } elseif {$__list_params} {
        if {$__part eq ""} {
            puts "VMCP_IPD_NOTE:NO_PROJECT"
        } else {
            set __tmp_name "vmcp_disc_[clock seconds]_[expr {int(rand()*9000)+1000}]"
            set __tmp_dir [file join $__scratch_dir $__tmp_name]
            file mkdir $__tmp_dir
            set __ce ""
            catch {create_ip -vlnv $__rvlnv -module_name $__tmp_name -dir $__tmp_dir} __ce
            set __tmp_ip [get_ips -quiet $__tmp_name]
            if {[llength $__tmp_ip] > 0} {
                puts "VMCP_IPD:target_kind=ip"
                catch {__vmcp_dump_obj_params [lindex $__tmp_ip 0] $__kws}
                catch {
                    set __xf [get_files -quiet "${__tmp_dir}/${__tmp_name}.xci"]
                    if {[llength $__xf] == 0} {
                        set __xf [get_files -quiet "*${__tmp_name}.xci"]
                    }
                    if {[llength $__xf] > 0} { remove_files $__xf }
                }
                catch {file delete -force $__tmp_dir}
            } else {
                catch {file delete -force $__tmp_dir}
                set __bd_ok [expr {[llength [get_bd_designs -quiet]] > 0}]
                if {$__bd_ok} {
                    set __bce ""
                    catch {create_bd_cell -type ip -vlnv $__rvlnv $__tmp_name} __bce
                    set __tmp_cell [list]
                    catch {set __tmp_cell [get_bd_cells -quiet $__tmp_name]}
                    if {[llength $__tmp_cell] > 0} {
                        puts "VMCP_IPD:target_kind=bd"
                        catch {__vmcp_dump_obj_params [lindex $__tmp_cell 0] $__kws}
                        catch {delete_bd_objs $__tmp_cell}
                    } else {
                        set __clean_err [string map {"\r" " " "\n" " "} $__bce]
                        puts "VMCP_IPD_ERR:DISCOVER_ERROR|$__clean_err"
                    }
                } else {
                    set __clean_err [string map {"\r" " " "\n" " "} $__ce]
                    if {[string match {*IPI only*} $__clean_err]
                            || [string match {*7-1663*} $__clean_err]} {
                        puts "VMCP_IPD_ERR:IPI_ONLY|$__rvlnv"
                    } else {
                        puts "VMCP_IPD_ERR:DISCOVER_ERROR|$__clean_err"
                    }
                }
            }
        }
    }
}
puts "VMCP_IPD:done"
""",
    ]
    return "\n".join(lines)


def _format_discover_err(err_type: str, detail: str, meta: dict[str, str]) -> str:
    if err_type == "NOT_FOUND":
        return f"未找到 IP 或 BD cell '{detail or meta.get('name', '')}'。"
    if err_type == "ABSENT":
        return f"当前 Vivado 目录未找到匹配 '{detail}' 的 IP。"
    if err_type == "WRONG_PART":
        parts = detail.split("|", 1)
        vlnv = parts[0] or meta.get("vlnv", "")
        part = parts[1] if len(parts) > 1 else meta.get("part", "")
        if "不支持" in detail:
            return detail
        return f"{vlnv} 不支持当前器件 {part}。"
    if err_type == "IPI_ONLY":
        if "仅支持" in detail:
            return detail
        target_vlnv = detail or meta.get("vlnv", "")
        return f"{target_vlnv} 仅支持在 Block Design 中例化，请先打开 BD 后再发现参数。"
    return detail or err_type


def parse_discover_ip_output(output: str, *, max_params: int = 80) -> dict[str, Any]:
    """Parse ``VMCP_IPD*`` output into a compact, token-frugal discovery dict."""
    meta: dict[str, str] = {}
    candidates: list[dict[str, str]] = []
    params: list[dict[str, str]] = []
    notes: list[str] = []
    err_type = ""
    err_msg = ""

    for raw in (output or "").splitlines():
        line = raw.strip()
        if line.startswith("VMCP_IPD:"):
            kv = line[len("VMCP_IPD:") :]
            if "=" in kv:
                k, v = kv.split("=", 1)
                meta[k.strip()] = v.strip()
        elif line.startswith("VMCP_IPD_CAND:"):
            parts = line[len("VMCP_IPD_CAND:") :].split("|", 2)
            if len(parts) >= 2:
                candidates.append(
                    {
                        "vlnv": parts[0].strip(),
                        "availability": parts[1].strip(),
                        "display_name": parts[2].strip() if len(parts) >= 3 else "",
                    }
                )
        elif line.startswith("VMCP_IPD_PARAM:"):
            parts = line[len("VMCP_IPD_PARAM:") :].split("|", 2)
            if parts and parts[0].strip():
                item: dict[str, str] = {
                    "key": parts[0].strip(),
                    "value": parts[1].strip() if len(parts) >= 2 else "",
                }
                if len(parts) >= 3 and parts[2].strip():
                    item["value_src"] = parts[2].strip()
                params.append(item)
        elif line.startswith("VMCP_IPD_NOTE:"):
            raw_note = line[len("VMCP_IPD_NOTE:") :].strip()
            if raw_note == "NO_PROJECT":
                notes.append(
                    "当前会话未打开工程，仅返回目录 VLNV 信息；打开工程后可枚举完整 CONFIG.* 参数。"
                )
            elif raw_note:
                notes.append(raw_note)
        elif line.startswith("VMCP_IPD_ERR:"):
            parts = line[len("VMCP_IPD_ERR:") :].split("|", 1)
            err_type = parts[0].strip()
            err_msg = parts[1].strip() if len(parts) >= 2 else err_type

    cap = max(1, min(int(max_params), 300))
    raw_total = meta.get("total_params", "")
    total_params = int(raw_total) if raw_total.isdigit() else len(params)
    truncated = len(params) > cap

    res: dict[str, Any] = {
        "status": "error" if err_type else "ok",
        "mode": meta.get("mode", ""),
        "part": meta.get("part", ""),
        "vlnv": meta.get("vlnv", ""),
        "availability": meta.get("availability", ""),
    }
    if meta.get("display_name"):
        res["display_name"] = meta["display_name"]
    if meta.get("target_kind"):
        res["target_kind"] = meta["target_kind"]
    if meta.get("name"):
        res["name"] = meta["name"]
    if err_type:
        res["error_type"] = err_type
        res["error_message"] = _format_discover_err(err_type, err_msg, meta)
    if candidates and (err_type or len(candidates) > 1):
        res["candidates"] = candidates[:15]
    if total_params or params:
        res["total_params"] = total_params
        res["matched_params"] = len(params)
        res["params"] = params[:cap]
        if truncated:
            res["params_truncated"] = True
            res["hint"] = (
                f"共匹配 {len(params)} 项（已截断至前 {cap} 项）；"
                "请传入更精确的 filter_keyword（支持逗号分隔多词，如 'clkout,reset,locked'）。"
            )
    if notes:
        res["notes"] = notes
    return res


# --------------------------------------------------------------------------- #
#  2. configure_ip Tcl builder & parser (Tcl 8.5+ safe, atomic + readback)
# --------------------------------------------------------------------------- #

_TCL_CHECK_ENABLERS_PROC = r"""
proc __vmcp_bool_val {v} {
    set lv [string tolower [string trim $v]]
    if {$lv eq "true" || $lv eq "1" || $lv eq "yes" || $lv eq "on"} { return 1 }
    if {$lv eq "false" || $lv eq "0" || $lv eq "no" || $lv eq "off"} { return 0 }
    return ""
}

proc __vmcp_check_enablers {obj cfg_list} {
    set have [dict create]
    foreach p [list_property $obj] {
        if {[string match -nocase "CONFIG.*" $p] && ![string match "*.VALUE_SRC" $p]} {
            set leaf [string toupper [string range $p 7 end]]
            dict set have $leaf $p
        }
    }
    set asked [dict create]
    foreach {k v} $cfg_list {
        dict set asked [string toupper [string range $k 7 end]] $v
    }
    set seen [dict create]
    foreach {k v} $cfg_list {
        set leaf [string toupper [string range $k 7 end]]
        set toks [list $leaf]
        set suf_re {^(.+)_(TYPE|MODE|WIDTH|FREQ|FREQUENCY|RATE|POLARITY|VALUE|SEL}
        append suf_re {|SOURCE|SIZE|DEPTH|NUM|COUNT|PHASE|DUTY_CYCLE)$}
        if {[regexp $suf_re $leaf -> stem]} {
            lappend toks $stem
        }
        if {[regexp {^([A-Z]+[0-9]+)_} $leaf -> numbered_head]} {
            if {[lsearch -exact $toks $numbered_head] < 0} { lappend toks $numbered_head }
        }
        set stripped [regsub {^C_} $leaf ""]
        set head [lindex [split $stripped _] 0]
        if {$head ne "" && [lsearch -exact $toks $head] < 0} { lappend toks $head }
        foreach t $toks {
            foreach cand [list "USE_$t" "ENABLE_$t" "EN_$t" "HAS_$t" "INCLUDE_$t" "IS_$t" \
                               "${t}_ENABLE" "${t}_EN" "${t}_USED" \
                               "C_USE_$t" "C_ENABLE_$t" "C_HAS_$t" "C_IS_$t" "C_INCLUDE_$t"] {
                if {$cand eq $leaf || ![dict exists $have $cand]} { continue }
                set ck [dict get $have $cand]
                set skey "${leaf}>${cand}"
                if {[dict exists $seen $skey]} { continue }
                if {[dict exists $asked $cand]
                        && [__vmcp_bool_val [dict get $asked $cand]] eq "1"} {
                    continue
                }
                set cur ""
                catch {set cur [get_property $ck $obj]}
                if {[__vmcp_bool_val $cur] eq "0"} {
                    dict set seen $skey 1
                    puts "VMCP_IPC_INERT:$k|$ck|$cur"
                }
            }
        }
    }
}
"""


def build_configure_ip_tcl(
    *,
    name: str,
    config: dict[str, str],
    vlnv: str = "",
    target: str = "auto",
    ip_dir: str = "",
    generate_targets: bool = False,
    scratch_dir: str | None = None,
) -> str:
    """Build an atomic, verified IP/BD configuration Tcl 8.5+ script."""
    clean_name = validate_ip_or_cell_name(name, "name")
    clean_vlnv = validate_vlnv_hint(vlnv, allow_glob=False) if vlnv else ""
    if target not in {"auto", "ip", "bd"}:
        raise ValueError("target 仅支持 'auto'、'ip' 或 'bd'。")
    dir_tcl = to_tcl_path(ip_dir.strip()) if ip_dir and ip_dir.strip() else '""'
    sdir = scratch_dir if scratch_dir is not None else _scratch_discovery_dir()
    cfg_expr = _tcl_dict_list_expr(config)

    lines = [
        _TCL_RESOLVE_VLNV_PROC.strip(),
        _TCL_CHECK_ENABLERS_PROC.strip(),
        f"set __name {tcl_quote(clean_name)}",
        f"set __vlnv_hint {tcl_quote(clean_vlnv)}",
        f"set __target {tcl_quote(target)}",
        f"set __ip_dir {dir_tcl}",
        f"set __scratch_dir {to_tcl_path(sdir)}",
        f"set __gen_targets {1 if generate_targets else 0}",
        f"set __cfg {cfg_expr}",
        r"""
set __part ""
if {[catch {set __part [get_property PART [current_project]]}]} {
    puts "VMCP_IPC_ERR:NO_PROJECT|NO_PROJECT"
    puts "VMCP_IPC:done"
} else {
    puts "VMCP_IPC:part=$__part"
    set __obj ""
    set __kind ""
    set __created 0

    if {$__target eq "bd" || $__target eq "auto"} {
        if {[llength [get_bd_designs -quiet]] > 0} {
            set __c [list]
            catch {set __c [get_bd_cells -quiet $__name]}
            if {[llength $__c] == 1} {
                set __obj [lindex $__c 0]
                set __kind "bd"
            }
        }
    }
    if {$__obj eq "" && ($__target eq "ip" || $__target eq "auto")} {
        set __i [list]
        catch {set __i [get_ips -quiet $__name]}
        if {[llength $__i] == 1} {
            set __obj [lindex $__i 0]
            set __kind "ip"
        }
    }

    set __abort 0
    if {$__obj eq ""} {
        if {$__vlnv_hint eq ""} {
            puts "VMCP_IPC_ERR:NOT_FOUND|$__name"
            set __abort 1
        } else {
            set __res [__vmcp_resolve_vlnv $__vlnv_hint $__part]
            lassign $__res __rstat __rvlnv __ravail __rdisp __rcands
            if {$__rstat eq "ABSENT"} {
                puts "VMCP_IPC_ERR:VLNV_NOT_FOUND|$__vlnv_hint"
                foreach __cd [lrange $__rcands 0 7] {
                    puts "VMCP_IPC_CAND:$__cd"
                }
                set __abort 1
            } elseif {$__ravail eq "WRONG_PART"} {
                puts "VMCP_IPC_ERR:WRONG_PART|$__rvlnv|$__part"
                set __abort 1
            } else {
                set __use_kind $__target
                if {$__use_kind eq "auto"} {
                    set __has_bd [expr {[llength [get_bd_designs -quiet]] > 0}]
                    set __use_kind [expr {$__has_bd ? "bd" : "ip"}]
                }
                if {$__use_kind eq "bd"} {
                    set __has_bd [expr {[llength [get_bd_designs -quiet]] > 0}]
                    if {!$__has_bd} {
                        puts "VMCP_IPC_ERR:NO_BD|$__name"
                        set __abort 1
                    } else {
                        set __ce ""
                        if {[catch {create_bd_cell -type ip -vlnv $__rvlnv $__name} __ce]} {
                            set __ce_s [string map {"\r" " " "\n" " "} $__ce]
                            puts "VMCP_IPC_ERR:CREATE_ERROR|$__ce_s"
                            set __abort 1
                        } else {
                            set __c2 [list]
                            catch {set __c2 [get_bd_cells -quiet $__name]}
                            if {[llength $__c2] == 1} {
                                set __obj [lindex $__c2 0]
                                set __kind "bd"
                                set __created 1
                            } else {
                                puts "VMCP_IPC_ERR:CREATE_ERROR|create_bd_cell_empty:$__name"
                                set __abort 1
                            }
                        }
                    }
                } else {
                    set __ce ""
                    if {$__ip_dir ne ""} {
                        file mkdir $__ip_dir
                        set __cmd [list create_ip -vlnv $__rvlnv \
                            -module_name $__name -dir $__ip_dir]
                        set __rc [catch {{*}$__cmd} __ce]
                    } else {
                        set __rc [catch {create_ip -vlnv $__rvlnv -module_name $__name} __ce]
                    }
                    set __i2 [get_ips -quiet $__name]
                    if {[llength $__i2] == 1} {
                        set __obj [lindex $__i2 0]
                        set __kind "ip"
                        set __created 1
                    } else {
                        set __ce_s [string map {"\r" " " "\n" " "} $__ce]
                        if {[string match {*IPI only*} $__ce_s]
                                || [string match {*7-1663*} $__ce_s]} {
                            puts "VMCP_IPC_ERR:IPI_ONLY|$__rvlnv"
                        } else {
                            puts "VMCP_IPC_ERR:CREATE_ERROR|$__ce_s"
                        }
                        set __abort 1
                    }
                }
            }
        }
    }

    if {!$__abort && $__obj ne ""} {
        set __actual_vlnv ""
        catch {set __actual_vlnv [get_property -quiet VLNV $__obj]}
        if {$__actual_vlnv eq ""} { catch {set __actual_vlnv [get_property -quiet IPDEF $__obj]} }
        puts "VMCP_IPC:target_kind=$__kind"
        puts "VMCP_IPC:name=$__name"
        puts "VMCP_IPC:vlnv=$__actual_vlnv"
        puts "VMCP_IPC:created=$__created"

        set __all_props [list_property $__obj]
        set __avail_cfg [list]
        foreach __p $__all_props {
            if {[string match "CONFIG.*" $__p] && ![string match "*.VALUE_SRC" $__p]} {
                lappend __avail_cfg $__p
            }
        }
        set __missing [list]
        foreach {__k __v} $__cfg {
            if {[lsearch -exact $__all_props $__k] < 0} {
                lappend __missing $__k
            }
        }
        if {[llength $__missing] > 0} {
            foreach __mk $__missing {
                puts "VMCP_IPC_MISSING:$__mk"
            }
            puts "VMCP_IPC_AVAIL:[join $__avail_cfg ,]"
            puts "VMCP_IPC_ERR:PARAM_NOT_FOUND|[join $__missing {, }]"
        } else {
            # Capture pre-apply baseline
            set __base [dict create]
            foreach {__k __v} $__cfg {
                set __bv ""
                catch {set __bv [get_property $__k $__obj]}
                dict set __base $__k $__bv
            }

            set __wm_ok [expr {[llength [info commands write_messages]] > 0}]
            set __wm_b ""
            set __wm_a ""
            set __wm_before_len 0
            if {$__wm_ok && [llength $__cfg] > 0} {
                set __wm_id "wm_[clock seconds]_[expr {int(rand()*9000)+1000}]"
                set __wm_b [file join $__scratch_dir "${__wm_id}_b.log"]
                set __wm_a [file join $__scratch_dir "${__wm_id}_a.log"]
                if {![catch {write_messages -severity {ERROR {CRITICAL WARNING} WARNING} \
                        -force $__wm_b}]} {
                    catch {
                        set __fp [open $__wm_b r]
                        set __wm_before_len [llength [split [read $__fp] "\n"]]
                        close $__fp
                    }
                } else {
                    set __wm_ok 0
                }
            }

            set __apply_failed 0
            if {[llength $__cfg] > 0} {
                set __aerr ""
                if {[catch {set_property -dict $__cfg $__obj} __aerr]} {
                    set __apply_failed 1
                    set __aerr_s [string map {"\r" " " "\n" " "} $__aerr]
                    puts "VMCP_IPC_APPLY_ERR:$__aerr_s"
                }
            }

            if {$__wm_ok && $__wm_a ne ""} {
                if {![catch {write_messages -severity {ERROR {CRITICAL WARNING} WARNING} \
                        -force $__wm_a}]} {
                    catch {
                        set __fp [open $__wm_a r]
                        set __all_lines [split [read $__fp] "\n"]
                        close $__fp
                        set __start [expr {$__wm_before_len > 0 ? $__wm_before_len - 1 : 0}]
                        foreach __ml [lrange $__all_lines $__start end] {
                            set __ml [string trim $__ml]
                            if {$__ml ne "" && ![string match "#*" $__ml]} {
                                puts "VMCP_IPC_MSG:$__ml"
                            }
                        }
                    }
                }
                catch {file delete -force $__wm_b $__wm_a}
            }

            if {!$__apply_failed} {
                foreach {__k __v} $__cfg {
                    set __bv [string map {"\r" " " "\n" " "} [dict get $__base $__k]]
                    set __av ""
                    catch {set __av [get_property $__k $__obj]}
                    set __av [string map {"\r" " " "\n" " "} $__av]
                    puts "VMCP_IPC_VER:$__k|$__bv|$__v|$__av"
                }
                catch {__vmcp_check_enablers $__obj $__cfg}

                if {$__gen_targets && $__kind eq "ip"} {
                    set __xf [get_files -quiet "${__name}.xci"]
                    if {[llength $__xf] == 0} { set __xf [get_files -quiet "*/${__name}.xci"] }
                    if {[llength $__xf] > 0} {
                        set __gerr ""
                        set __gcmd [list generate_target {instantiation_template synthesis} $__xf]
                        if {[catch {{*}$__gcmd} __gerr]} {
                            set __gerr_s [string map {"\r" " " "\n" " "} $__gerr]
                            puts "VMCP_IPC_GEN_ERR:$__gerr_s"
                        } else {
                            puts "VMCP_IPC:generated_targets=1"
                        }
                    }
                }
            }
        }
    }
    puts "VMCP_IPC:done"
}
""",
    ]
    return "\n".join(lines)


def build_reproducible_tcl_snippet(
    *,
    name: str,
    target_kind: str,
    vlnv: str,
    created: bool,
    effective_config: dict[str, str],
    ip_dir: str = "",
) -> str:
    """Generate a clean, copy-ready Vivado Tcl snippet reproducing the verified IP config."""
    lines: list[str] = []
    if created and vlnv:
        if target_kind == "bd":
            lines.append(f"create_bd_cell -type ip -vlnv {vlnv} {name}")
        else:
            dir_part = f" -dir {to_tcl_path(ip_dir)}" if ip_dir else ""
            lines.append(f"create_ip -vlnv {vlnv} -module_name {name}{dir_part}")
    if effective_config:
        getter = f"[get_bd_cells {name}]" if target_kind == "bd" else f"[get_ips {name}]"
        pairs = " ".join(f"{k} {tcl_quote(v)}" for k, v in effective_config.items())
        lines.append(f"set_property -dict [list {pairs}] {getter}")
    return "\n".join(lines)


def _format_configure_err(err_type: str, detail: str, meta: dict[str, str]) -> str:
    if err_type == "NO_PROJECT":
        return "当前会话未打开工程，请先 open_project 或 create_project。"
    if err_type == "NOT_FOUND":
        if "未找到" in detail:
            return detail
        return f"未找到 IP 或 BD cell '{detail}'；如需新建请传入 vlnv 参数。"
    if err_type == "VLNV_NOT_FOUND":
        if "未在" in detail:
            return detail
        return f"未在当前 Vivado IP 目录中找到 '{detail}'。"
    if err_type == "WRONG_PART":
        if "不支持" in detail:
            return detail
        parts = detail.split("|", 1)
        vlnv = parts[0] or meta.get("vlnv", "")
        part = parts[1] if len(parts) > 1 else meta.get("part", "")
        return f"{vlnv} 不支持当前工程器件 {part}（已提前拦截，避免创建失败）。"
    if err_type == "NO_BD":
        if "未打开" in detail:
            return detail
        return (
            "target='bd' 但当前没有打开的 Block Design"
            "（请先 open_bd_design 或 create_bd_design）。"
        )
    if err_type == "IPI_ONLY":
        if "仅支持" in detail:
            return detail
        return f"{detail} 仅支持 Block Design，请打开 BD 并传 target='bd'。"
    if err_type == "PARAM_NOT_FOUND":
        if "参数不存在" in detail:
            return detail
        return f"参数不存在于当前 IP 属性表: {detail}"
    return detail or err_type


def parse_configure_ip_output(
    output: str,
    *,
    name: str,
    requested_config: dict[str, str],
    ip_dir: str = "",
) -> dict[str, Any]:
    """Parse ``VMCP_IPC*`` markers + raw Vivado console output into a verified JSON report."""
    meta: dict[str, str] = {}
    missing_keys: list[str] = []
    avail_keys: list[str] = []
    candidates: list[str] = []
    apply_err = ""
    gen_err = ""
    err_type = ""
    err_msg = ""
    applied: dict[str, dict[str, str]] = {}
    reverted: list[dict[str, str]] = []
    snapped: list[dict[str, str]] = []
    inert_warnings: list[dict[str, str]] = []

    for raw in (output or "").splitlines():
        line = raw.strip()
        if line.startswith("VMCP_IPC:"):
            kv = line[len("VMCP_IPC:") :]
            if "=" in kv:
                k, v = kv.split("=", 1)
                meta[k.strip()] = v.strip()
        elif line.startswith("VMCP_IPC_MISSING:"):
            missing_keys.append(line[len("VMCP_IPC_MISSING:") :].strip())
        elif line.startswith("VMCP_IPC_AVAIL:"):
            raw_av = line[len("VMCP_IPC_AVAIL:") :].strip()
            if raw_av:
                avail_keys = [x.strip() for x in raw_av.split(",") if x.strip()]
        elif line.startswith("VMCP_IPC_CAND:"):
            candidates.append(line[len("VMCP_IPC_CAND:") :].strip())
        elif line.startswith("VMCP_IPC_APPLY_ERR:"):
            apply_err = line[len("VMCP_IPC_APPLY_ERR:") :].strip()
        elif line.startswith("VMCP_IPC_GEN_ERR:"):
            gen_err = line[len("VMCP_IPC_GEN_ERR:") :].strip()
        elif line.startswith("VMCP_IPC_ERR:"):
            parts = line[len("VMCP_IPC_ERR:") :].split("|", 1)
            err_type = parts[0].strip()
            err_msg = parts[1].strip() if len(parts) >= 2 else err_type
        elif line.startswith("VMCP_IPC_VER:"):
            parts = line[len("VMCP_IPC_VER:") :].split("|", 3)
            if len(parts) == 4:
                k, before, want, actual = (p.strip() for p in parts)
                verdict = classify_param_readback(want, before, actual)
                entry = {
                    "before": before,
                    "want": want,
                    "after": actual,
                    "verdict": verdict,
                }
                applied[k] = entry
                if verdict == "REVERTED":
                    reverted.append({"key": k, **entry})
                elif verdict == "NEAREST":
                    snapped.append({"key": k, **entry})
        elif line.startswith("VMCP_IPC_INERT:"):
            parts = line[len("VMCP_IPC_INERT:") :].split("|", 2)
            if len(parts) == 3:
                inert_warnings.append(
                    {
                        "param": parts[0].strip(),
                        "enabler": parts[1].strip(),
                        "enabler_value": parts[2].strip(),
                        "hint": (
                            f"{parts[0].strip()} 已写入，但使能开关 {parts[1].strip()}="
                            f"{parts[2].strip()} 仍处于关闭状态，对应功能/端口不会生效。"
                        ),
                    }
                )

    silent_ignores = extract_silent_ignore_warnings(output)
    created = meta.get("created") == "1"
    target_kind = meta.get("target_kind", "")
    vlnv = meta.get("vlnv", "")

    result: dict[str, Any] = {
        "name": meta.get("name") or name,
        "target_kind": target_kind,
        "vlnv": vlnv,
        "part": meta.get("part", ""),
        "created": created,
    }

    if err_type:
        result["status"] = "error"
        result["error_type"] = err_type
        result["error_message"] = _format_configure_err(err_type, err_msg, meta)
        if candidates:
            result["candidates"] = candidates[:8]
        if missing_keys:
            result["missing_params"] = missing_keys
            if avail_keys:
                result["suggestions"] = {
                    mk: suggest_similar_params(mk, avail_keys) for mk in missing_keys
                }
        return result

    if apply_err:
        effective_err = _extract_real_apply_error(apply_err, output)
        cls, extra = classify_apply_error(effective_err, output)
        result["status"] = "error"
        result["error_type"] = cls
        result["error_message"] = effective_err
        result.update(extra)
        if silent_ignores:
            result["silent_ignore_warnings"] = silent_ignores
        return result

    # Determine final honest status from readback + silent-ignore + inert checks
    has_problems = bool(reverted or silent_ignores or inert_warnings or gen_err)
    result["status"] = "partial" if has_problems else "ok"
    if applied:
        result["applied"] = applied
    if snapped:
        result["snapped"] = snapped
    if reverted:
        result["reverted"] = reverted
    if inert_warnings:
        result["inert_warnings"] = inert_warnings
    if silent_ignores:
        result["silent_ignore_warnings"] = silent_ignores
    if meta.get("generated_targets") == "1":
        result["generated_targets"] = True
    if gen_err:
        result["generate_targets_error"] = gen_err

    # Reproducible Tcl snippet using actual verified readback values
    effective_cfg = {
        k: applied[k]["after"] if k in applied else v for k, v in requested_config.items()
    }
    snippet = build_reproducible_tcl_snippet(
        name=result["name"],
        target_kind=target_kind or "ip",
        vlnv=vlnv,
        created=created,
        effective_config=effective_cfg,
        ip_dir=ip_dir,
    )
    if snippet:
        result["tcl_snippet"] = snippet

    return result


def bundled_ipcfg_tcl_path() -> Path:
    """Return the path to the bundled Tcl 8.5+ ``otter_ipcfg.tcl`` helper library."""
    return Path(__file__).resolve().parent / "scripts" / "otter_ipcfg.tcl"

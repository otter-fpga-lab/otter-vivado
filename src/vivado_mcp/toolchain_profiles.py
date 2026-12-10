"""工具链 Profile 隔离、复旦微日志降噪、Hook 链式防踩踏与纯 ASCII 沙盒辅助（UX-03/04/06/07）。

纯 Python 标准库实现；不修改宿主机全局环境变量，所有环境变量注入仅作用于子进程。
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vivado_mcp.config import get_vivado_variant_info, get_vivado_version, normalize_path
from vivado_mcp.project_layout import user_cache_root

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

_PROFILES_ENV = "OTTER_VIVADO_PROFILES_FILE"
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FMSH_NOISE_RE = re.compile(
    r"Unrecognized character|^\s*\r?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ToolchainProfile:
    """命名 Vivado/国产兼容工具链配置（含子进程隔离环境变量）。"""

    name: str
    vivado_path: str
    env: dict[str, str] = field(default_factory=dict)
    vendor: str = "xilinx"
    source: str = "auto"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "vivado_path": self.vivado_path,
            "version_from_path": get_vivado_version(self.vivado_path),
            "vendor": self.vendor,
            "env_keys": sorted(self.env.keys()),
            "source": self.source,
        }


def profiles_config_path() -> Path:
    """返回工具链配置文件路径（OTTER_VIVADO_PROFILES_FILE 或缓存 profiles.toml）。"""
    override = os.environ.get(_PROFILES_ENV, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return user_cache_root() / "profiles.toml"


def _load_configured_profiles(path: Path | None = None) -> dict[str, ToolchainProfile]:
    cfg_path = path or profiles_config_path()
    if not cfg_path.is_file():
        return {}
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"无法解析工具链配置 {cfg_path}: {exc}") from exc

    raw_profiles = data.get("profiles", {})
    if not isinstance(raw_profiles, dict):
        raise ValueError(f"工具链配置 {cfg_path} 的 [profiles] 必须是表。")

    loaded: dict[str, ToolchainProfile] = {}
    for name, item in raw_profiles.items():
        if not _PROFILE_NAME_RE.fullmatch(str(name)):
            raise ValueError(f"非法的工具链 profile 名：{name!r}")
        if not isinstance(item, dict):
            raise ValueError(f"profile {name!r} 必须是 TOML 表。")
        vpath = str(item.get("vivado_path") or "").strip()
        if not vpath:
            raise ValueError(f"profile {name!r} 缺少 vivado_path。")
        raw_env = item.get("env", {})
        if not isinstance(raw_env, dict):
            raise ValueError(f"profile {name!r} 的 env 必须是键值对表。")
        env_map = {str(k): str(v) for k, v in raw_env.items() if str(k).strip()}
        vendor = str(item.get("vendor") or "").strip().lower()
        if not vendor:
            vendor = "fmsh" if ("fmk" in vpath.lower() or "JFM_PATH" in env_map) else "xilinx"
        loaded[name] = ToolchainProfile(
            name=name,
            vivado_path=normalize_path(os.path.abspath(os.path.expanduser(vpath))),
            env=env_map,
            vendor=vendor,
            source=str(cfg_path),
        )
    return loaded


def _discover_auto_profiles() -> dict[str, ToolchainProfile]:
    """只读发现常见本机 Xilinx / 复旦微 Vivado 安装并生成默认 Profile 名称。"""
    found: dict[str, ToolchainProfile] = {}
    patterns = (
        ["C:/Xilinx/Vivado/*/bin/vivado.bat", "D:/Xilinx/Vivado/*/bin/vivado.bat"]
        if sys.platform == "win32"
        else ["/tools/Xilinx/Vivado/*/bin/vivado", "/opt/Xilinx/Vivado/*/bin/vivado"]
    )
    for pat in patterns:
        for raw in sorted(glob.glob(pat)):
            if not os.path.isfile(raw):
                continue
            norm = normalize_path(os.path.abspath(raw))
            tag = Path(raw).parent.parent.name
            safe_tag = re.sub(r"[^A-Za-z0-9]+", "_", tag).strip("_").lower()
            _ver, _variant, detected_vendor = get_vivado_variant_info(norm)
            is_fmsh = (
                detected_vendor == "Fudan Micro"
                or any(tok in safe_tag for tok in ("fmk", "fmsh", "jfmp", "fmp", "jfm", "fmql"))
            )
            prof_name = f"fmsh_{safe_tag}" if is_fmsh else f"xilinx_{safe_tag}"
            if prof_name in found:
                continue
            env_map: dict[str, str] = {}
            if is_fmsh and sys.platform == "win32":
                # 仅探测标准默认安装位置，存在时注入子进程隔离变量
                for env_k, candidates in (
                    ("JFM_PATH", ("C:/FDW/kits_5_4_0_2/JFM_Kits", "C:/FDW/JFM_Kits")),
                    ("FMSH_PROCISE_PATH", ("C:/FudanMicro/Procise",)),
                    ("FMSH_HWDT_PATH", ("C:/Program Files/FudanMicro/VultureHWDT",)),
                ):
                    for cand in candidates:
                        if os.path.isdir(cand):
                            env_map[env_k] = cand
                            break
            found[prof_name] = ToolchainProfile(
                name=prof_name,
                vivado_path=norm,
                env=env_map,
                vendor="fmsh" if is_fmsh else "xilinx",
                source="auto",
            )
    return found


def list_toolchain_profiles(config_path: Path | None = None) -> list[dict[str, Any]]:
    """合并自动发现与用户 profiles.toml（用户配置覆盖同名自动条目）。"""
    merged = _discover_auto_profiles()
    merged.update(_load_configured_profiles(config_path))
    return [merged[k].to_dict() for k in sorted(merged)]


_WATCH_TIERS = frozenset({"small", "medium", "large", "auto"})


def resolve_toolchain_profile(
    profile_name: str, *, config_path: Path | None = None
) -> ToolchainProfile:
    """按名称解析工具链 Profile；找不到或可执行文件不存在时明确报错，不悄悄回退。"""
    key = str(profile_name or "").strip()
    if not key:
        raise ValueError("profile 名称不能为空。")
    if key.lower() in _WATCH_TIERS:
        raise ValueError(
            f"profile={key!r}：profile 是工具链配置名，不是 watch 档位；watch 档位自动判定。"
            "Xilinx 不传 profile（或用 xilinx_2024_2 等已注册名）。"
        )
    merged = _discover_auto_profiles()
    merged.update(_load_configured_profiles(config_path))
    if key not in merged:
        names = sorted(merged)
        avail = ", ".join(names[:6]) or "(无)"
        if len(names) > 6:
            avail += f" 等共 {len(names)} 个"
        raise ValueError(
            f"未找到工具链 profile {key!r}；当前可用：{avail}。"
            f"可在 {profiles_config_path()} 中配置 [profiles.{key}]。"
        )
    prof = merged[key]
    if not os.path.isfile(prof.vivado_path):
        raise FileNotFoundError(
            f"profile {key!r} 指向的 Vivado 不存在：{prof.vivado_path}"
        )
    return prof


def merge_profile_env(
    base_env: dict[str, str], profile: ToolchainProfile | None
) -> dict[str, str]:
    """将 Profile 隔离环境变量合并到子进程 env 副本中（绝不污染 os.environ）。"""
    out = dict(base_env)
    if profile and profile.env:
        out.update(profile.env)
    return out


# ---------------------------------------------------------------------------
# UX-04: 复旦微 2022.1 391k 乱码日志过滤与干净 .vds/.vdi 优先选择
# ---------------------------------------------------------------------------


def is_fmsh_noise_line(line: str) -> bool:
    """识别复旦微 2022.1 runme.log 刷屏的 'Unrecognized character' CR 乱码行。"""
    return "Unrecognized character" in line


def filter_vendor_log_noise(text: str) -> tuple[str, int]:
    """过滤复旦微乱码噪声行，返回 (干净文本, 被过滤行数)。"""
    if "Unrecognized character" not in text:
        return text, 0
    kept: list[str] = []
    dropped = 0
    for ln in text.splitlines():
        if "Unrecognized character" in ln:
            dropped += 1
            continue
        kept.append(ln)
    return "\n".join(kept), dropped


def pick_preferred_run_log(run_dir: Path) -> Path | None:
    """在 run 目录中优先挑选无乱码的 .vds/.vdi 日志，缺失时回退 runme.log。"""
    if not run_dir.is_dir():
        return None
    runme = run_dir / "runme.log"
    clean_cands: list[Path] = []
    try:
        for entry in sorted(run_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file() and entry.suffix.lower() in {".vds", ".vdi"}:
                clean_cands.append(entry)
    except OSError:
        clean_cands = []

    if clean_cands:
        # 若 runme.log 存在且非常庞大（>4 MiB，常见复微 391k 乱码）或含乱码特征，直接优先 .vds/.vdi
        if not runme.is_file():
            return max(clean_cands, key=lambda p: p.stat().st_mtime)
        try:
            rm_size = runme.stat().st_size
            noisy = rm_size > 4 * 1024 * 1024
            if not noisy and rm_size > 0:
                with runme.open("rb") as fh:
                    sample = fh.read(32768).decode("utf-8", errors="replace")
                noisy = sample.count("Unrecognized character") >= 10
            if noisy:
                return max(clean_cands, key=lambda p: p.stat().st_mtime)
        except OSError:
            return max(clean_cands, key=lambda p: p.stat().st_mtime)
    return runme if runme.is_file() else (clean_cands[0] if clean_cands else None)


# ---------------------------------------------------------------------------
# UX-06: Hook 链式防踩踏与策略先后顺序保护
# ---------------------------------------------------------------------------


def build_chained_hook_tcl(
    hook_paths: list[str | Path],
    *,
    output_path: str | Path | None = None,
) -> str:
    """生成依次 source 多个 Tcl 钩子的链式 wrapper 脚本，避免槽位相互覆盖。"""
    normalized = [normalize_path(str(p).strip()) for p in hook_paths if str(p).strip()]
    if not normalized:
        raise ValueError("hook_paths 不能为空。")
    lines = [
        "# Auto-generated chained Vivado step hook wrapper (otter-vivado UX-06)",
        "# Preserves existing project hooks alongside vendor/patch hooks.",
    ]
    for idx, hp in enumerate(normalized, 1):
        lines.append(f'puts "VMCP_HOOK_CHAIN: [{idx}/{len(normalized)}] source {hp}"')
        lines.append(f"source -encoding utf-8 {{{hp}}}")
    content = "\n".join(lines) + "\n"
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8", newline="\n")
    return content


def build_safe_strategy_and_hook_tcl(
    *,
    run_name: str = "impl_1",
    strategy: str = "",
    step_hook_prop: str = "STEPS.SYNTH_DESIGN.TCL.PRE",
    extra_hook: str = "",
    wrapper_dir: str = "",
) -> str:
    """生成「先设策略、再检测已有 Hook 并链式挂载」的安全 Tcl 片段（防策略洗掉 Hook）。"""
    lines: list[str] = [
        f"set __vmcp_run [get_runs {{{run_name}}}]",
    ]
    if strategy.strip():
        lines.append(f'set_property strategy {{{strategy.strip()}}} $__vmcp_run')
    if extra_hook.strip():
        eh = normalize_path(extra_hook.strip())
        wdir = normalize_path(wrapper_dir.strip()) if wrapper_dir.strip() else "[pwd]"
        wdir_expr = f"{{{wdir}}}" if wrapper_dir.strip() else wdir
        safe_prop = re.sub(r"[^A-Za-z0-9_]+", "_", step_hook_prop.lower()).strip("_")
        lines.extend([
            f'set __vmcp_prev [string trim [get_property {step_hook_prop} $__vmcp_run]]',
            f'set __vmcp_new  {{{eh}}}',
            'if {$__vmcp_prev eq "" || '
            '[file normalize $__vmcp_prev] eq [file normalize $__vmcp_new]} {',
            f'    set_property {step_hook_prop} $__vmcp_new $__vmcp_run',
            '} else {',
            f'    set __vmcp_wrap [file join {wdir_expr} "chained_{run_name}_{safe_prop}.tcl"]',
            '    set __vmcp_fd [open $__vmcp_wrap w]',
            '    puts $__vmcp_fd "source -encoding utf-8 {$__vmcp_prev}"',
            '    puts $__vmcp_fd "source -encoding utf-8 {$__vmcp_new}"',
            '    close $__vmcp_fd',
            f'    set_property {step_hook_prop} $__vmcp_wrap $__vmcp_run',
            '    puts "VMCP_HOOK_CHAINED:$__vmcp_wrap"',
            '}',
        ])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# UX-07: UTF-8 BOM 自动剥离与纯 ASCII 沙盒回拷
# ---------------------------------------------------------------------------


def strip_utf8_bom_to_copy(source_tcl: Path, target_dir: Path) -> tuple[Path, bool]:
    """若 Tcl 脚本带 UTF-8 BOM，在 target_dir 生成无 BOM 副本并返回 (可用路径, 是否剥离)。"""
    raw = source_tcl.read_bytes()
    if not raw.startswith(b"\xef\xbb\xbf"):
        return source_tcl, False
    target_dir.mkdir(parents=True, exist_ok=True)
    clean_path = target_dir / f"nobom_{source_tcl.name}"
    clean_path.write_bytes(raw[3:])
    return clean_path, True


def allocate_ascii_sandbox(slug: str = "run") -> Path:
    """在用户缓存下分配纯 ASCII 沙盒目录，用于避开中文归档目录的 Vivado/Questa 路径故障。"""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(slug or "run")).strip("_") or "run"
    sandbox = user_cache_root() / "sandbox" / safe[:48]
    if not str(sandbox).isascii():
        raise ValueError(f"缓存根目录本身含非 ASCII 字符，请设置 OTTER_VIVADO_CACHE_DIR：{sandbox}")
    sandbox.mkdir(parents=True, exist_ok=True)
    return sandbox


def sync_sandbox_outputs(
    sandbox_dir: str | Path,
    dest_dir: str | Path,
    *,
    patterns: tuple[str, ...] = ("*.rpt", "*.log", "*.bit", "*.ltx", "*.mmi", "*.xsa", "*.json"),
) -> list[str]:
    """将纯 ASCII 沙盒中匹配的结果文件回拷到目标目录（支持中文归档目录）。"""
    src_root = Path(sandbox_dir)
    dst_root = Path(dest_dir)
    if not src_root.is_dir():
        raise FileNotFoundError(f"沙盒目录不存在：{src_root}")
    dst_root.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    seen: set[str] = set()
    for pat in patterns:
        for item in sorted(src_root.glob(pat)):
            if not item.is_file():
                continue
            key = os.path.normcase(str(item.resolve()))
            if key in seen:
                continue
            seen.add(key)
            dst = dst_root / item.name
            shutil.copy2(item, dst)
            copied.append(str(dst))
    return copied

"""工程目录约定：只解析 Debug/Download/脚本/笔记/Vivado 运行目录/回收站位置。

工程根 = ``.xpr`` 所在目录。默认约定：

- ``Debug/``：可见的过程文件目录，按 ``Debug/YYYYMMDD_<主题>/`` 分子目录；
  ``Debug/NOTES.md`` 是唯一的关键点记录；``Debug/scripts/`` 放智能体生成的脚本。
- ``Download/``：交付固件与说明（本模块只给出路径）。
- Vivado 运行目录：与 Windows 开始菜单快捷方式一致，``%APPDATA%\\Xilinx\\Vivado``。
- 回收站：向上查找最近的 ``99_垃圾堆``；找不到返回 ``None``，绝不自动创建。

工程根下可选 ``otter-vivado.toml`` 的 ``[layout]`` 覆盖上述各项。``resolve_layout``
只读解析、不创建任何目录；需要新建调试子目录时显式调用 ``new_debug_subdir``。
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - 3.10 依赖 pyproject 中的条件依赖 tomli
    import tomli as tomllib

CONFIG_NAME = "otter-vivado.toml"
TRASH_NAME = "99_垃圾堆"
LAYOUT_KEYS = (
    "debug_dir", "download_dir", "scripts_dir", "notes_file", "vivado_cwd", "trash_dir",
)
_DEFAULTS = {
    "debug_dir": "Debug",
    "download_dir": "Download",
    "scripts_dir": "Debug/scripts",
    "notes_file": "Debug/NOTES.md",
}
_CACHE_ENV = "OTTER_VIVADO_CACHE_DIR"
_XPR_SEARCH_DEPTH = 4
DEFAULT_DEBUG_SIZE_LIMIT_BYTES = 1024 * 1024 * 1024  # 1 GiB
DEFAULT_HYGIENE_MAX_FILES = 10_000
DEFAULT_HYGIENE_TIMEOUT_SECONDS = 2.0
_LEFTOVER_HIDDEN_NAMES = (".vmcp", ".work", ".otter")
_CONVENTION_SCRIPT_EXTS = frozenset({".ps1", ".py", ".sh", ".tcl", ".bat", ".cmd", ".mjs"})
_CONVENTION_SCRIPT_NAMES = frozenset({"makefile", "gnumakefile"})
_CONVENTION_SCRIPT_DIRS = ("tools", "scripts")
_CONVENTION_SKIP_DIRS = frozenset({
    ".git", ".work", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache",
})
_CONVENTION_SCRIPT_MAX_DEPTH = 3
_CONVENTION_SCRIPT_MAX_FILES = 200
_CONVENTION_SCRIPT_MAX_BYTES = 256 * 1024
_GITIGNORE_MAX_BYTES = 512 * 1024
_WORK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])\.work(?![A-Za-z0-9_.-])")
_IS_JUNCTION = getattr(os.path, "isjunction", None)
_MAX_RESERVED_AUTO_DIRS = 1024
_RESERVED_LOCK = threading.Lock()
_RESERVED_AUTO_DIRS: dict[str, bool] = {}


class LayoutError(ValueError):
    """工程目录约定无法解析（路径不存在、多个 .xpr 或配置非法）。"""


@dataclass(frozen=True)
class ProjectLayout:
    """解析后的工程目录约定；路径均为绝对路径，trash_dir/xpr/config_path 可为 None。"""

    project_root: Path
    xpr: Path | None
    debug_dir: Path
    notes_file: Path
    scripts_dir: Path
    download_dir: Path
    vivado_cwd: Path
    trash_dir: Path | None
    config_path: Path | None
    rules: tuple[str, ...]

    def to_dict(self) -> dict:
        def text(value: Path | None) -> str | None:
            return None if value is None else str(value)

        return {
            "project_root": str(self.project_root),
            "xpr": text(self.xpr),
            "debug_dir": str(self.debug_dir),
            "notes_file": str(self.notes_file),
            "scripts_dir": str(self.scripts_dir),
            "download_dir": str(self.download_dir),
            "vivado_cwd": str(self.vivado_cwd),
            "trash_dir": text(self.trash_dir),
            "config_path": text(self.config_path),
            "rules": list(self.rules),
        }


def _absolute(path: Path) -> Path:
    return Path(os.path.normpath(os.path.abspath(path)))


def default_vivado_cwd() -> Path:
    """Vivado 运行目录默认值（.Xil/.jou/.log 的落点），不创建目录。

    Windows 与开始菜单 GUI 快捷方式的“起始位置”一致：``%APPDATA%\\Xilinx\\Vivado``。
    Linux 桌面入口没有统一的起始目录（通常落在 ``~`` 并散落日志），因此取 Vivado
    在 Linux 上的每用户数据目录 ``~/.Xilinx/Vivado``，与 Windows 语义对应。
    """
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return _absolute(base / "Xilinx" / "Vivado")
    return _absolute(Path.home() / ".Xilinx" / "Vivado")


def user_cache_root() -> Path:
    """本插件的用户缓存根目录，不创建目录。

    ``OTTER_VIVADO_CACHE_DIR`` 可显式覆盖（测试与受限环境使用）；Windows 为
    ``%LOCALAPPDATA%\\otter-vivado``，其它平台为 ``$XDG_CACHE_HOME/otter-vivado``
    （缺省 ``~/.cache/otter-vivado``）。
    """
    override = os.environ.get(_CACHE_ENV)
    if override:
        return _absolute(Path(override).expanduser())
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".cache"
    return _absolute(base / "otter-vivado")


def project_cache_key(project_dir: str | os.PathLike) -> str:
    """规范化工程路径的短哈希 + 工程目录名，用作用户缓存子目录名。"""
    absolute = os.path.normpath(os.path.abspath(project_dir))
    normalized = os.path.normcase(absolute)
    digest = hashlib.sha256(normalized.replace("\\", "/").encode("utf-8")).hexdigest()[:12]
    name = re.sub(r"[^\w.-]+", "_", Path(absolute).name).strip("._") or "project"
    return f"{digest}_{name[:40]}"


def _find_trash(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        candidate = directory / TRASH_NAME
        if candidate.is_dir():
            return candidate
    return None


def _single_xpr(directory: Path) -> Path | None:
    """目录内唯一 .xpr；没有返回 None，多个时报错要求显式指定。"""
    try:
        candidates = sorted(
            p for p in directory.iterdir() if p.suffix.lower() == ".xpr" and p.is_file()
        )
    except OSError as exc:
        raise LayoutError(f"无法读取工程目录 {directory}：{exc}") from exc
    if len(candidates) > 1:
        names = "、".join(p.name for p in candidates)
        raise LayoutError(f"目录 {directory} 含多个 .xpr（{names}），请传入具体的 .xpr 路径。")
    return candidates[0] if candidates else None


def _load_config(path: Path) -> dict[str, str]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise LayoutError(f"无法读取配置 {path}：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise LayoutError(f"配置 {path} 不是 UTF-8 文本：{exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise LayoutError(f"配置 {path} 不是合法 TOML：{exc}") from exc
    unknown = set(data) - {"layout"}
    if unknown:
        raise LayoutError(
            f"配置 {path} 含未知表/键：{', '.join(sorted(unknown))}；只支持 [layout]。"
        )
    layout = data.get("layout", {})
    if not isinstance(layout, dict):
        raise LayoutError(f"配置 {path} 的 layout 必须是 [layout] 表。")
    unknown = set(layout) - set(LAYOUT_KEYS)
    if unknown:
        raise LayoutError(
            f"配置 {path} 的 [layout] 含未知键：{', '.join(sorted(unknown))}；"
            f"可用键：{', '.join(LAYOUT_KEYS)}。"
        )
    for key, value in layout.items():
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise LayoutError(f"配置 {path} 的 [layout].{key} 必须是非空路径字符串。")
    return {key: value.strip() for key, value in layout.items()}


def _configured(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return _absolute(path if path.is_absolute() else root / path)


def _display(path: Path | None, root: Path) -> str:
    if path is None:
        return "null"
    try:
        return path.relative_to(root).as_posix() + ("/" if path.suffix == "" else "")
    except ValueError:
        return str(path)


def _rules(root: Path, values: dict[str, Path | None]) -> tuple[str, ...]:
    def show(key: str) -> str:
        return _display(values[key], root)

    trash = (
        f"需要丢弃的文件移到 {show('trash_dir')}，由用户最终删除。"
        if values["trash_dir"] is not None
        else "未找到 99_垃圾堆：不要自动创建回收站，需要丢弃文件时先问用户。"
    )
    return (
        "持久工程（无论有/无 GUI 创建）一律落盘原生磁盘 <PRJ>.xpr；"
        "顶层 RTL <CHIP>_TOP.sv/.v 放 <PRJ>.srcs/sources_1/new/ 第一层，子模块按功能分类；"
        "单模块资源/时序评估走 run_ooc_synth 临时隔离编译，不污染正式工程。",
        "高危红线：严禁对已含非空 <PRJ>.srcs/ 的工程根直接执行 `create_project ... -force`"
        "（Vivado 会静默清空整棵 .srcs 源码树且无警告；勿被 [Common 17-53] 诱导加 -force）。"
        "已有 .xpr 改用 open_project；已有 .srcs 补建 .xpr 请用 scaffold_vivado_project "
        "或先同盘原子暂存 .srcs。",
        "不要在工程内创建 .work、.vmcp、.otter 等隐藏目录或自造工作树。",
        "仿真 TB 源码放 <PRJ>.srcs/sim_1/new/，仿真驱动脚本放 scripts/sim/，"
        "所有仿真运行产物（xsim/Questa work/、xelab.log、*.pb）统一落入 <PRJ>.sim/，"
        "不要散落工程根或 sim_1/。",
        f"过程文件（导出、实验、临时报告）放 {show('debug_dir')}<YYYYMMDD_主题>/ 子目录，"
        "用完随手清理。",
        f"关键结论只追加到 {show('notes_file')}，不另建零散笔记。",
        f"智能体生成的脚本放 {show('scripts_dir')}；"
        "临时脚本不要挂到 run 的 TCL.PRE/POST；严禁挂指向工程外或 %TEMP% 的钩子；"
        "确需规避（见 PITFALLS C3）时用工程内脚本。",
        "构建使用 Vivado 原生 .runs/.gen 目录，重新编译直接覆盖，不另建工作树。",
        f"交付固件与 .xsa 留存放 {show('download_dir')}"
        f"（多版本直接单层 {show('download_dir')}<标签>/，不套 archive/），"
        "并更新 Download/README.md 说明用途与 SHA-256。",
        f"Vivado 运行目录（.Xil/.jou/.log）默认 {values['vivado_cwd']}，不要落在工程根。",
        trash,
    )


def resolve_layout(project: str | os.PathLike) -> ProjectLayout:
    """解析工程目录约定；接受 .xpr 路径或工程目录。只读，不创建任何目录。"""
    if project is None or not str(project).strip():
        raise LayoutError("需要工程 .xpr 路径或工程目录。")
    if "\x00" in str(project):
        raise LayoutError("工程路径不能包含 NUL 字符。")
    path = _absolute(Path(str(project).strip()).expanduser())
    if path.suffix.lower() == ".xpr":
        if not path.is_file():
            raise LayoutError(f"工程文件不存在：{path}")
        root, xpr = path.parent, path
    elif path.is_dir():
        root, xpr = path, _single_xpr(path)
    else:
        raise LayoutError(f"工程路径不存在或不是 .xpr/目录：{path}")

    config_path = root / CONFIG_NAME
    config = _load_config(config_path) if config_path.is_file() else {}
    values: dict[str, Path | None] = {
        key: _configured(root, config.get(key, default)) for key, default in _DEFAULTS.items()
    }
    values["vivado_cwd"] = (
        _configured(root, config["vivado_cwd"]) if "vivado_cwd" in config
        else default_vivado_cwd()
    )
    values["trash_dir"] = (
        _configured(root, config["trash_dir"]) if "trash_dir" in config else _find_trash(root)
    )
    return ProjectLayout(
        project_root=root,
        xpr=xpr,
        debug_dir=values["debug_dir"],
        notes_file=values["notes_file"],
        scripts_dir=values["scripts_dir"],
        download_dir=values["download_dir"],
        vivado_cwd=values["vivado_cwd"],
        trash_dir=values["trash_dir"],
        config_path=config_path if config_path.is_file() else None,
        rules=_rules(root, values),
    )


def _norm_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _format_bytes(num_bytes: int) -> str:
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} GiB"
    if num_bytes >= 1024 ** 2:
        return f"{num_bytes / (1024 ** 2):.2f} MiB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.2f} KiB"
    return f"{num_bytes} B"


def _trash_suggestion(trash_dir: Path | None, target_desc: str) -> str:
    if trash_dir is not None:
        return (
            f"请核对不再需要后，手动将{target_desc}移入 {trash_dir} 并写清单（清单.md/清单.json），"
            "不要直接删除；本工具保持只读，不自动移动。"
        )
    return (
        f"请先向用户确认目标回收站目录（未找到 {TRASH_NAME}，不要自动创建），"
        f"确认后手动将{target_desc}移入 trash_dir 并写清单（清单.md/清单.json）；"
        "本工具保持只读，不自动移动。"
    )


@dataclass(frozen=True)
class _DirScanStats:
    total_bytes: int
    scanned_files: int
    truncated: bool
    timed_out: bool


def _scan_dir_size(
    root: Path,
    *,
    max_files: int = DEFAULT_HYGIENE_MAX_FILES,
    timeout_seconds: float = DEFAULT_HYGIENE_TIMEOUT_SECONDS,
) -> _DirScanStats:
    """有界扫描目录总大小（受文件数上限和超时保护，不跟随目录符号链接）。"""
    if not root.is_dir() or root.is_symlink():
        return _DirScanStats(0, 0, False, False)
    if max_files <= 0:
        return _DirScanStats(0, 0, True, False)
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    stack: list[Path] = [root]
    total_bytes = 0
    scanned_files = 0
    scanned_dirs = 0
    max_dirs = max(1, max_files)
    while stack:
        if time.monotonic() >= deadline:
            return _DirScanStats(total_bytes, scanned_files, True, True)
        if scanned_dirs >= max_dirs:
            return _DirScanStats(total_bytes, scanned_files, True, False)
        current = stack.pop()
        scanned_dirs += 1
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if time.monotonic() >= deadline:
                        return _DirScanStats(total_bytes, scanned_files, True, True)
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            if scanned_files >= max_files:
                                return _DirScanStats(total_bytes, scanned_files, True, False)
                            scanned_files += 1
                            try:
                                total_bytes += entry.stat(follow_symlinks=False).st_size
                            except OSError:
                                pass
                    except OSError:
                        continue
        except OSError:
            continue
    return _DirScanStats(total_bytes, scanned_files, False, False)


def _is_link_or_junction(path: Path | os.DirEntry) -> bool:
    """检查路径是否为符号链接或 Windows 目录联接（junction）。"""
    if path.is_symlink():
        return True
    if _IS_JUNCTION is not None:
        try:
            return bool(_IS_JUNCTION(path))
        except OSError:
            return False
    return False


def _find_git_chain(directory: Path) -> tuple[Path | None, list[Path]]:
    """向上查找 .git 仓根，返回 (git_root, 从仓根到 directory 的目录链)。"""
    chain: list[Path] = []
    for current in (directory, *directory.parents):
        chain.append(current)
        if os.path.lexists(current / ".git"):
            return current, list(reversed(chain))
    return None, [directory]


def _compile_gitignore_glob(pattern: str) -> re.Pattern[str]:
    """将单条 .gitignore 模式转换为完整匹配正则。"""
    parts: list[str] = ["^"]
    i = 0
    length = len(pattern)
    while i < length:
        ch = pattern[i]
        if ch == "*" and i + 1 < length and pattern[i + 1] == "*":
            if i + 2 < length and pattern[i + 2] == "/":
                parts.append("(?:.+/)?")
                i += 3
                continue
            if i + 2 == length:
                parts.append(".*")
                i += 2
                continue
        if ch == "*":
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            end = i + 1
            if end < length and pattern[end] in ("!", "^"):
                end += 1
            if end < length and pattern[end] == "]":
                end += 1
            while end < length and pattern[end] != "]":
                end += 1
            if end < length and "/" not in pattern[i:end + 1]:
                inner = pattern[i + 1:end]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                parts.append(f"[{inner}]")
                i = end + 1
            else:
                parts.append(r"\[")
                i += 1
        elif ch == "\\" and i + 1 < length:
            parts.append(re.escape(pattern[i + 1]))
            i += 2
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    flags = re.IGNORECASE if os.name == "nt" else 0
    return re.compile("".join(parts), flags)


def _parse_gitignore_rule(raw_line: str) -> tuple[bool, bool, bool, re.Pattern[str]] | None:
    """解析单行 .gitignore 规则，返回 (negated, dir_only, anchored, regex)。"""
    line = re.sub(r"(?<!\\) +$", "", raw_line.rstrip("\r\n"))
    if not line or line.startswith("#"):
        return None
    negated = False
    if line.startswith("!"):
        negated = True
        line = line[1:]
    if not line:
        return None
    dir_only = line.endswith("/")
    pattern = line.rstrip("/")
    if not pattern:
        return None
    anchored = pattern.startswith("/") or "/" in pattern
    pattern = pattern.lstrip("/")
    if not pattern:
        return None
    return negated, dir_only, anchored, _compile_gitignore_glob(pattern)


def _read_bounded_text(path: Path, max_bytes: int) -> str | None:
    """只读并受字节上限保护地读取 UTF-8 文本，跳过符号链接。"""
    if _is_link_or_junction(path) or not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes)
    except OSError:
        return None
    return raw.decode("utf-8-sig", errors="replace")


def _eval_gitignore_target(
    target_path: Path,
    *,
    is_dir: bool,
    parsed_chain: list[tuple[Path, list[tuple[bool, bool, bool, re.Pattern[str]]]]],
) -> bool:
    ignored = False
    for base_dir, rules in parsed_chain:
        if not rules:
            continue
        rel_posix = target_path.relative_to(base_dir).as_posix()
        for negated, dir_only, anchored, regex in rules:
            if dir_only and not is_dir:
                continue
            subject = rel_posix if anchored else target_path.name
            if regex.match(subject):
                ignored = not negated
    return ignored


def _is_gitignored(candidate: Path, *, git_chain: list[Path]) -> bool:
    """沿从仓根到 candidate.parent 的 .gitignore 链求值是否被忽略（含祖先目录与否定规则）。"""
    candidate_is_dir = candidate.is_dir() and not _is_link_or_junction(candidate)
    parsed_chain: list[tuple[Path, list[tuple[bool, bool, bool, re.Pattern[str]]]]] = []
    for base_dir in git_chain:
        text = _read_bounded_text(base_dir / ".gitignore", _GITIGNORE_MAX_BYTES)
        if text is None:
            parsed_chain.append((base_dir, []))
            continue
        rules = [
            rule
            for raw_line in text.splitlines()
            if (rule := _parse_gitignore_rule(raw_line)) is not None
        ]
        parsed_chain.append((base_dir, rules))

    for idx in range(1, len(git_chain)):
        if _eval_gitignore_target(
            git_chain[idx], is_dir=True, parsed_chain=parsed_chain[:idx],
        ):
            return True

    return _eval_gitignore_target(
        candidate, is_dir=candidate_is_dir, parsed_chain=parsed_chain,
    )


def _is_convention_script_name(name: str) -> bool:
    lower = name.lower()
    return lower in _CONVENTION_SCRIPT_NAMES or Path(lower).suffix in _CONVENTION_SCRIPT_EXTS


def _iter_repo_scripts(
    scan_roots: list[Path],
    *,
    max_files: int,
    deadline: float,
) -> Iterator[Path]:
    """在工程根与仓根下广度优先收集根级脚本及 tools/、scripts/ 内脚本。"""
    if max_files <= 0:
        return
    emitted = 0
    seen_files: set[str] = set()
    queue: deque[tuple[Path, int]] = deque()
    seen_dirs: set[str] = set()

    for root in scan_roots:
        if time.monotonic() >= deadline or emitted >= max_files:
            return
        try:
            with os.scandir(root) as entries:
                root_files = sorted(
                    (e for e in entries if e.is_file(follow_symlinks=False)),
                    key=lambda e: e.name.lower(),
                )
        except OSError:
            root_files = []
        for entry in root_files:
            if not _is_convention_script_name(entry.name):
                continue
            path = Path(entry.path)
            key = _norm_key(path)
            if key not in seen_files:
                seen_files.add(key)
                emitted += 1
                yield path
                if emitted >= max_files:
                    return
        for sub_name in _CONVENTION_SCRIPT_DIRS:
            sub = root / sub_name
            sub_key = _norm_key(sub)
            if sub_key not in seen_dirs and sub.is_dir() and not _is_link_or_junction(sub):
                seen_dirs.add(sub_key)
                queue.append((sub, 1))

    while queue:
        if time.monotonic() >= deadline or emitted >= max_files:
            return
        current, depth = queue.popleft()
        try:
            with os.scandir(current) as entries:
                sorted_entries = sorted(entries, key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in sorted_entries:
            if time.monotonic() >= deadline:
                return
            try:
                if entry.is_dir(follow_symlinks=False):
                    if (
                        not _is_link_or_junction(entry)
                        and depth < _CONVENTION_SCRIPT_MAX_DEPTH
                        and entry.name not in _CONVENTION_SKIP_DIRS
                    ):
                        sub_path = Path(entry.path)
                        sub_key = _norm_key(sub_path)
                        if sub_key not in seen_dirs:
                            seen_dirs.add(sub_key)
                            queue.append((sub_path, depth + 1))
                elif (
                    entry.is_file(follow_symlinks=False)
                    and _is_convention_script_name(entry.name)
                ):
                    path = Path(entry.path)
                    key = _norm_key(path)
                    if key not in seen_files:
                        seen_files.add(key)
                        emitted += 1
                        yield path
                        if emitted >= max_files:
                            return
            except OSError:
                continue


def _detect_rtl_studio_delegation(scan_root: Path, *, deadline: float) -> bool:
    """兼容 otter-rtl-library：识别 tools/rtl_common.py -> studio_bridge -> rtl_studio 委托。"""
    tools_dir = scan_root / "tools"
    if not tools_dir.is_dir() or _is_link_or_junction(tools_dir):
        return False
    common_text = _read_bounded_text(tools_dir / "rtl_common.py", _CONVENTION_SCRIPT_MAX_BYTES)
    bridge_text = _read_bounded_text(tools_dir / "studio_bridge.py", _CONVENTION_SCRIPT_MAX_BYTES)
    if not common_text or not bridge_text:
        return False
    delegates_common = (
        "studio_bridge" in common_text
        and re.search(r"""load\(\s*["']rtl_common["']\s*\)""", common_text) is not None
    )
    uses_studio_context = "rtl_studio" in bridge_text and "LibraryContext" in bridge_text
    if not (delegates_common and uses_studio_context):
        return False

    env_home = os.environ.get("RTL_STUDIO_HOME", "").strip()
    studio_root = Path(env_home).expanduser() if env_home else scan_root.parent / "otter-rtl-studio"
    if os.path.lexists(studio_root) and _is_link_or_junction(studio_root):
        return False
    studio_pkg = studio_root / "rtl_studio"
    if not os.path.lexists(studio_pkg):
        return True
    if _is_link_or_junction(studio_pkg) or not studio_pkg.is_dir():
        return False

    checked = 0
    try:
        with os.scandir(studio_pkg) as entries:
            py_files = sorted(
                (
                    e for e in entries
                    if (
                        e.is_file(follow_symlinks=False)
                        and not _is_link_or_junction(e)
                        and e.name.endswith(".py")
                    )
                ),
                key=lambda e: e.name.lower(),
            )
    except OSError:
        return False
    for entry in py_files:
        if checked >= 50 or time.monotonic() >= deadline:
            break
        checked += 1
        text = _read_bounded_text(Path(entry.path), _CONVENTION_SCRIPT_MAX_BYTES)
        if text and _WORK_TOKEN_RE.search(text):
            return True
    return False


def _has_repo_work_convention(scan_roots: list[Path], *, timeout_seconds: float) -> bool:
    """检查仓库脚本中是否明确约定使用独立的 .work 路径/词元。"""
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    for script_path in _iter_repo_scripts(
        scan_roots, max_files=_CONVENTION_SCRIPT_MAX_FILES, deadline=deadline,
    ):
        if time.monotonic() >= deadline:
            return False
        text = _read_bounded_text(script_path, _CONVENTION_SCRIPT_MAX_BYTES)
        if text and _WORK_TOKEN_RE.search(text):
            return True
    for scan_root in scan_roots:
        if time.monotonic() >= deadline:
            return False
        if _detect_rtl_studio_delegation(scan_root, deadline=deadline):
            return True
    return False


def _is_convention_work_dir(candidate: Path, *, timeout_seconds: float) -> bool:
    """判断工程根 .work 目录是否同时满足已 .gitignore 忽略且有仓库脚本明确约定。"""
    if not candidate.is_dir() or _is_link_or_junction(candidate):
        return False
    git_root, git_chain = _find_git_chain(candidate.parent)
    if not _is_gitignored(candidate, git_chain=git_chain):
        return False
    scan_roots = [candidate.parent]
    if git_root is not None and _norm_key(git_root) != _norm_key(candidate.parent):
        scan_roots.append(git_root)
    return _has_repo_work_convention(scan_roots, timeout_seconds=timeout_seconds)


_ROOT_CLUTTER_EXACT = frozenset({
    "xelab.log", "xvlog.log", "xsim.log", "xsim.jou",
    "xelab.pb", "xvlog.pb", "xsim.pb",
    "vivado.log", "vivado.jou", "tight_setup_hold_pins.txt",
})
_ROOT_CLUTTER_PATTERNS = (
    re.compile(r"^vivado_pid\d+\.(str|debug|zip)$", re.IGNORECASE),
    re.compile(r"^hs_err_pid\d+\.log$", re.IGNORECASE),
    re.compile(r"^webtalk.*\.(log|jou)$", re.IGNORECASE),
)
_SIM_RUNTIME_DIR_PATTERNS = (
    re.compile(r"^questa_", re.IGNORECASE),
    re.compile(r"^work(_.*)?$", re.IGNORECASE),
    re.compile(r"^xsim\.dir$", re.IGNORECASE),
)
_DELIVERABLE_EXTS = frozenset({".bit", ".bin", ".xsa", ".pdi", ".mcs"})
_DATED_TRASH_RE = re.compile(r"99_垃圾堆[/\\]\d{8}")
_XPR_ABS_PATH_RE = re.compile(
    r'<Project\b[^>]*?\bPath="([A-Za-z]:[/\\][^"]+|/[^"]+|\\\\[^"]+)"',
    re.DOTALL,
)
_XPR_TOP_MODULE_RE = re.compile(r'<Option\s+Name="TopModule"\s+Val="([^"]+)"')


def _is_root_clutter_file(name: str) -> bool:
    low = name.lower()
    if low in _ROOT_CLUTTER_EXACT:
        return True
    return any(p.match(name) for p in _ROOT_CLUTTER_PATTERNS)


def _inspect_extended_hygiene(layout: ProjectLayout, items: list[dict[str, Any]]) -> None:
    """扩展只读卫生体检：根目录仿真日志残留、sim_1 运行目录污染、.xpr 绝对路径、Download 清单等。"""
    root = layout.project_root

    # 1. 工程根散落的仿真/Vivado 日志与过程文件
    clutter_files: list[str] = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False) and _is_root_clutter_file(entry.name):
                    clutter_files.append(entry.name)
                    if len(clutter_files) >= 20:
                        break
    except OSError:
        clutter_files = []
    if clutter_files:
        clutter_files.sort()
        items.append({
            "kind": "root_sim_log_clutter",
            "severity": "warning",
            "path": str(root),
            "files": clutter_files,
            "message": (
                f"工程根存在 {len(clutter_files)} 个仿真/Vivado 临时日志残留"
                f"（{', '.join(clutter_files[:6])}{'...' if len(clutter_files) > 6 else ''}）；"
                "仿真运行目录应落在 <PRJ>.sim/，Vivado 会话 cwd 应落在 vivado_cwd。"
            ),
            "suggestion": _trash_suggestion(layout.trash_dir, "工程根散落的仿真/日志残留"),
        })

    # 2. .srcs/sim_1/ 中的仿真运行目录污染 或 工程根 sim_tmp/
    stem = layout.xpr.stem if layout.xpr else root.name
    sim1_dir = root / f"{stem}.srcs" / "sim_1"
    polluted_sim_dirs: list[Path] = []
    if sim1_dir.is_dir() and not _is_link_or_junction(sim1_dir):
        try:
            with os.scandir(sim1_dir) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False) and any(
                        p.match(entry.name) for p in _SIM_RUNTIME_DIR_PATTERNS
                    ):
                        polluted_sim_dirs.append(Path(entry.path))
                        if len(polluted_sim_dirs) >= 20:
                            break
        except OSError:
            pass
    root_sim_tmp = root / "sim_tmp"
    if root_sim_tmp.is_dir() and not _is_link_or_junction(root_sim_tmp):
        polluted_sim_dirs.append(root_sim_tmp)
    if polluted_sim_dirs:
        polluted_sim_dirs.sort(key=lambda p: p.name.lower())
        preview = ", ".join(p.name for p in polluted_sim_dirs[:6])
        more = "..." if len(polluted_sim_dirs) > 6 else ""
        items.append({
            "kind": "sim_source_runtime_pollution",
            "severity": "warning",
            "path": str(polluted_sim_dirs[0]),
            "paths": [str(p) for p in polluted_sim_dirs],
            "message": (
                f"仿真源码目录或工程根混入 {len(polluted_sim_dirs)} 个仿真运行目录"
                f"（{preview}{more}）；脚本应放 scripts/sim/，编译库/日志应落入 {stem}.sim/。"
            ),
            "suggestion": _trash_suggestion(layout.trash_dir, "混入源码区的仿真运行目录"),
        })

    # 3. .xpr 首部绝对 Path 漂移 & 顶层 RTL 位置检查
    if layout.xpr is not None and layout.xpr.is_file():
        head_text = _read_bounded_text(layout.xpr, 8192) or ""
        abs_m = _XPR_ABS_PATH_RE.search(head_text)
        if abs_m:
            items.append({
                "kind": "xpr_absolute_path_drift",
                "severity": "warning",
                "path": str(layout.xpr),
                "recorded_path": abs_m.group(1),
                "expected_path": layout.xpr.name,
                "message": (
                    f"{layout.xpr.name} 顶行 Path 被改写为绝对路径（{abs_m.group(1)}），"
                    "会污染 Git diff 并在换目录/换机时失效。"
                ),
                "suggestion": (
                    f"运行 vivado-mcp normalize-xpr \"{layout.xpr}\" "
                    "（或 promote_vivado_artifacts(..., normalize_xpr=True)）还原为相对 Path。"
                ),
            })

        # 顶层 RTL 位置（仅 info 提示）
        src_new = root / f"{stem}.srcs" / "sources_1" / "new"
        if src_new.is_dir() and not _is_link_or_junction(src_new):
            full_xpr = _read_bounded_text(layout.xpr, 256 * 1024) or head_text
            top_m = _XPR_TOP_MODULE_RE.search(full_xpr)
            if top_m:
                top_mod = top_m.group(1).strip()
                if top_mod and not any(
                    (src_new / f"{top_mod}{ext}").is_file() for ext in (".sv", ".v")
                ):
                    nested: Path | None = None
                    try:
                        with os.scandir(src_new) as sub_entries:
                            for sub in sub_entries:
                                if not sub.is_dir(follow_symlinks=False):
                                    continue
                                for ext in (".sv", ".v"):
                                    cand = Path(sub.path) / f"{top_mod}{ext}"
                                    if cand.is_file():
                                        nested = cand
                                        break
                                if nested is not None:
                                    break
                    except OSError:
                        nested = None
                    if nested is not None:
                        items.append({
                            "kind": "top_rtl_not_at_root",
                            "severity": "info",
                            "path": str(nested),
                            "top_module": top_mod,
                            "message": (
                                f"顶层模块 {top_mod} 当前位于子目录 "
                                f"{nested.relative_to(root).as_posix()}，"
                                f"建议放在 {stem}.srcs/sources_1/new/ 第一层以便一眼识别。"
                            ),
                            "suggestion": (
                                "新建工程统一将 <CHIP>_TOP.sv/.v 放 sources_1/new/ 第一层；"
                                "老工程按需调整。"
                            ),
                        })

    # 4. Download/ 缺少 README.md 或存在未登记的根目录交付物
    if layout.download_dir.is_dir() and not _is_link_or_junction(layout.download_dir):
        deliverables: list[str] = []
        try:
            with os.scandir(layout.download_dir) as entries:
                for entry in entries:
                    if (
                        entry.is_file(follow_symlinks=False)
                        and Path(entry.name).suffix.lower() in _DELIVERABLE_EXTS
                    ):
                        deliverables.append(entry.name)
        except OSError:
            deliverables = []
        if deliverables:
            deliverables.sort()
            dl_readme = layout.download_dir / "README.md"
            if not dl_readme.is_file():
                items.append({
                    "kind": "download_missing_manifest",
                    "severity": "warning",
                    "path": str(layout.download_dir),
                    "files": deliverables,
                    "message": (
                        f"Download 目录已有 {len(deliverables)} 个交付文件"
                        f"（{', '.join(deliverables[:5])}），"
                        "但缺少 Download/README.md 说明用途与哈希。"
                    ),
                    "suggestion": (
                        "使用 promote_vivado_artifacts 或手动补充 "
                        "Download/README.md 记录各文件用途与 SHA-256。"
                    ),
                })
            else:
                readme_text = _read_bounded_text(dl_readme, 256 * 1024) or ""
                undoc = [name for name in deliverables if name not in readme_text]
                if undoc:
                    items.append({
                        "kind": "download_undocumented_files",
                        "severity": "info",
                        "path": str(dl_readme),
                        "files": undoc,
                        "message": (
                            f"Download/README.md 尚未登记以下交付文件：{', '.join(undoc[:6])}。"
                        ),
                        "suggestion": (
                            "使用 promote_vivado_artifacts 更新清单"
                            "或在 Download/README.md 补记用途与 SHA-256。"
                        ),
                    })

    # 5. otter-vivado.toml 中把长期目录写死成一次性日期垃圾堆路径
    if layout.config_path is not None and layout.config_path.is_file():
        cfg_text = _read_bounded_text(layout.config_path, 64 * 1024) or ""
        if _DATED_TRASH_RE.search(cfg_text):
            items.append({
                "kind": "dated_trash_in_config",
                "severity": "warning",
                "path": str(layout.config_path),
                "message": (
                    f"{layout.config_path.name} 将长期目录（如 debug_dir/vivado_cwd）"
                    "指向了带日期的 99_垃圾堆 子目录，容易造成后续调试文件落错位置。"
                ),
                "suggestion": (
                    '建议将 [layout] 恢复为固定目录（如 debug_dir = "Debug"、'
                    'download_dir = "Download"），移除一次性日期垃圾堆路径。'
                ),
            })


def inspect_layout_hygiene(
    layout: ProjectLayout,
    *,
    debug_size_limit_bytes: int = DEFAULT_DEBUG_SIZE_LIMIT_BYTES,
    max_files: int = DEFAULT_HYGIENE_MAX_FILES,
    timeout_seconds: float = DEFAULT_HYGIENE_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """只读检查工程目录卫生状况：残留隐藏目录、单数 script/ 与超限 debug_dir。"""
    items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    search_roots: list[tuple[str, Path]] = [("project_root", layout.project_root)]
    if _norm_key(layout.debug_dir) != _norm_key(layout.project_root) and layout.debug_dir.is_dir():
        search_roots.append(("debug_dir", layout.debug_dir))

    for location, base in search_roots:
        loc_label = "工程根" if location == "project_root" else "Debug 目录"
        for name in _LEFTOVER_HIDDEN_NAMES:
            candidate = base / name
            key = _norm_key(candidate)
            if key in seen_paths or not os.path.lexists(candidate):
                continue
            seen_paths.add(key)
            if (
                location == "project_root"
                and name == ".work"
                and _is_convention_work_dir(candidate, timeout_seconds=timeout_seconds)
            ):
                debug_display = _display(layout.debug_dir, layout.project_root)
                items.append({
                    "kind": "convention_work_dir",
                    "severity": "info",
                    "name": name,
                    "location": location,
                    "path": str(candidate),
                    "message": (
                        f"在{loc_label}发现 {name}：{candidate}"
                        "（已列入 .gitignore 且仓库脚本中有明确约定，降级为提示；"
                        "智能体仍不得用作草稿，Vivado 过程文件走 Debug/）。"
                    ),
                    "suggestion": (
                        f"此 {name} 为仓库脚本约定的构建目录，可按原有脚本流程保留；"
                        "智能体仍不得用作草稿，"
                        f"Vivado 过程文件请放 {debug_display}<YYYYMMDD_主题>/。"
                    ),
                })
                continue
            items.append({
                "kind": "leftover_hidden_dir",
                "severity": "warning",
                "name": name,
                "location": location,
                "path": str(candidate),
                "message": (
                    f"在{loc_label}发现残留 {name}：{candidate}"
                    "（应改用用户缓存或 Debug/<YYYYMMDD_主题>/）。"
                ),
                "suggestion": _trash_suggestion(layout.trash_dir, f"残留的 {name}"),
            })

    singular_script = layout.project_root / "script"
    if singular_script.is_dir() and _norm_key(singular_script) != _norm_key(layout.scripts_dir):
        items.append({
            "kind": "singular_script_dir",
            "severity": "warning",
            "path": str(singular_script),
            "expected_scripts_dir": str(layout.scripts_dir),
            "message": (
                f"工程根存在误建的单数目录 script/：{singular_script}，"
                f"而约定的 scripts_dir 为 {layout.scripts_dir}。"
            ),
            "suggestion": _trash_suggestion(
                layout.trash_dir,
                f"多余的 script/（先确认脚本已迁入 {layout.scripts_dir}）",
            ),
        })

    if layout.debug_dir.is_dir():
        scan = _scan_dir_size(
            layout.debug_dir,
            max_files=max_files,
            timeout_seconds=timeout_seconds,
        )
        if scan.total_bytes > debug_size_limit_bytes:
            prefix = "至少 " if scan.truncated else ""
            suffix = "（扫描受文件数上限或超时保护提前结束）" if scan.truncated else ""
            items.append({
                "kind": "oversized_debug_dir",
                "severity": "warning",
                "path": str(layout.debug_dir),
                "total_bytes": scan.total_bytes,
                "threshold_bytes": debug_size_limit_bytes,
                "scanned_files": scan.scanned_files,
                "truncated": scan.truncated,
                "timed_out": scan.timed_out,
                "message": (
                    f"debug_dir 总大小已达 {prefix}{_format_bytes(scan.total_bytes)}"
                    f"（超过阈值 {_format_bytes(debug_size_limit_bytes)}，"
                    f"已扫 {scan.scanned_files} 个文件）{suffix}：{layout.debug_dir}。"
                ),
                "suggestion": _trash_suggestion(layout.trash_dir, "旧 Debug 子目录"),
            })
        elif scan.truncated:
            reason = (
                f"达到扫描超时上限（{timeout_seconds:.1f}s）"
                if scan.timed_out
                else f"达到扫描文件数上限（{max_files} 个文件）"
            )
            items.append({
                "kind": "debug_dir_scan_truncated",
                "severity": "warning",
                "path": str(layout.debug_dir),
                "total_bytes": scan.total_bytes,
                "threshold_bytes": debug_size_limit_bytes,
                "scanned_files": scan.scanned_files,
                "truncated": True,
                "timed_out": scan.timed_out,
                "message": (
                    f"debug_dir 扫描因{reason}提前结束（已扫 {scan.scanned_files} 个文件、"
                    f"累计 {_format_bytes(scan.total_bytes)}，未超过阈值 "
                    f"{_format_bytes(debug_size_limit_bytes)}，总大小未知）：{layout.debug_dir}。"
                ),
                "suggestion": _trash_suggestion(layout.trash_dir, "旧 Debug 子目录"),
            })

    _inspect_extended_hygiene(layout, items)
    return items


def _debug_dir_of(layout: ProjectLayout | dict) -> Path:
    if isinstance(layout, ProjectLayout):
        return layout.debug_dir
    if isinstance(layout, dict) and layout.get("debug_dir"):
        return Path(layout["debug_dir"])
    raise LayoutError("layout 需要 debug_dir。")


def _topic_slug(topic: str) -> str:
    slug = re.sub(r"[^\w-]+", "_", str(topic or "")).strip("_")
    return slug[:48] or "debug"


def _candidate_names(topic: str, now: datetime | None):
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    base = f"{stamp}_{_topic_slug(topic)}"
    yield base
    for index in range(2, 1000):
        yield f"{base}_{index}"


def consume_reserved_debug_subdir(path: str | os.PathLike) -> bool:
    """若 ``path`` 为 ``create_parent=False`` 预留的自动输出目录，则消费并返回 True。"""
    key = _norm_key(Path(path).expanduser())
    with _RESERVED_LOCK:
        return bool(_RESERVED_AUTO_DIRS.pop(key, False))


def discard_reserved_debug_subdir(path: str | os.PathLike) -> None:
    """在提交/校验失败时移除未使用的自动目录预留标记。"""
    consume_reserved_debug_subdir(path)


def reserve_debug_subdir(
    layout: ProjectLayout | dict,
    topic: str,
    *,
    now: datetime | None = None,
    create_parent: bool = True,
) -> Path:
    """返回尚不存在的 ``YYYYMMDD_HHMMSS_<topic>`` 路径（不创建子目录本身）。

    ``create_parent=True``（默认）时确保父目录 ``debug_dir`` 存在，供要求
    “父目录存在的新目录”的严格导出入口使用；传 ``create_parent=False`` 时
    保持只读并登记自动预留标记，留待写盘阶段按需创建父目录。
    """
    debug_dir = _debug_dir_of(layout)
    if create_parent:
        debug_dir.mkdir(parents=True, exist_ok=True)
    for name in _candidate_names(topic, now):
        candidate = debug_dir / name
        if os.path.lexists(candidate):
            continue
        key = _norm_key(candidate)
        with _RESERVED_LOCK:
            if key in _RESERVED_AUTO_DIRS:
                continue
            if not create_parent:
                _RESERVED_AUTO_DIRS[key] = True
                while len(_RESERVED_AUTO_DIRS) > _MAX_RESERVED_AUTO_DIRS:
                    _RESERVED_AUTO_DIRS.pop(next(iter(_RESERVED_AUTO_DIRS)))
            return candidate
    raise LayoutError(f"{debug_dir} 下同名调试目录过多，请清理或显式指定 output_dir。")


def new_debug_subdir(
    layout: ProjectLayout | dict, topic: str, *, now: datetime | None = None,
) -> Path:
    """创建 ``<debug_dir>/YYYYMMDD_HHMMSS_<topic>``；同名时追加 ``_2``、``_3`` 后缀。"""
    debug_dir = _debug_dir_of(layout)
    debug_dir.mkdir(parents=True, exist_ok=True)
    for name in _candidate_names(topic, now):
        candidate = debug_dir / name
        try:
            candidate.mkdir(exist_ok=False)
        except FileExistsError:
            continue
        return candidate
    raise LayoutError(f"{debug_dir} 下同名调试目录过多，请清理后重试。")


def find_project_from_path(path: str | os.PathLike) -> Path | None:
    """从工程内文件（如 .runs/impl_1/*.dcp）向上查找唯一 .xpr；找不到返回 None。"""
    start = _absolute(Path(path).expanduser())
    directories = [start] if start.is_dir() else []
    directories.extend(start.parents)
    for directory in directories[:_XPR_SEARCH_DEPTH + 1]:
        try:
            found = _single_xpr(directory)
        except LayoutError:
            return None
        if found is not None:
            return found
    return None


_QUERY_SESSION_XPR = (
    "if {[catch {current_project} __vmcp_layout_p] || $__vmcp_layout_p eq {}} {\n"
    "    puts \"VMCP_LAYOUT_XPR:NONE\"\n"
    "} else {\n"
    "    set __vmcp_layout_d [get_property DIRECTORY [current_project]]\n"
    "    set __vmcp_layout_n [get_property NAME [current_project]]\n"
    "    puts \"VMCP_LAYOUT_XPR:[file normalize "
    "[file join $__vmcp_layout_d $__vmcp_layout_n.xpr]]\"\n"
    "}"
)


async def query_session_xpr(session, timeout: float = 10.0) -> str | None:
    """读取会话当前工程的 .xpr 路径；未打开工程或查询失败返回 None（只读查询）。"""
    try:
        result = await session.execute(_QUERY_SESSION_XPR, timeout=timeout)
    except Exception:
        return None
    if getattr(result, "is_error", False):
        return None
    for line in str(getattr(result, "output", "")).splitlines():
        line = line.strip()
        if line.startswith("VMCP_LAYOUT_XPR:"):
            value = line[len("VMCP_LAYOUT_XPR:"):].strip()
            return value if value and value != "NONE" else None
    return None


NO_PROJECT_FOR_OUTPUT = (
    "未传 output_dir，且无法从当前会话推出工程（未打开工程或查询失败）；"
    "请先打开工程，或显式传入 output_dir（父目录已存在的新目录）。"
)


async def default_output_dir(
    session, topic: str, *, hint_path: str | None = None, create_parent: bool = True,
) -> str:
    """按工程约定预留 ``Debug/YYYYMMDD_HHMMSS_<topic>``（不创建子目录本身）。

    ``hint_path`` 是工程内文件（如 DCP），优先从它向上查找 .xpr；否则取会话当前工程。
    推不出工程时抛出带中文说明的 LayoutError。``create_parent=False`` 时不创建 Debug/。
    """
    xpr: str | Path | None = find_project_from_path(hint_path) if hint_path else None
    if xpr is None and session is not None:
        xpr = await query_session_xpr(session)
    if not xpr:
        raise LayoutError(NO_PROJECT_FOR_OUTPUT)
    return str(reserve_debug_subdir(resolve_layout(xpr), topic, create_parent=create_parent))

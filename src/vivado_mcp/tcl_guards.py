"""Vivado Tcl 高危操作静态预检护栏。

核心防线：Vivado 的 ``create_project <name> <dir> -force`` 在目标目录已存在
``<name>.srcs/`` 时会**零警告静默清空整棵源码树**（RTL、XDC、TB、IP 配置等）。
本模块在启动批处理或交互 Tcl 前静态检查待执行 Tcl、``cwd``、``output_dir``
与 ``tcl_args``，默认拦截对非空 ``*.srcs/`` 的破坏性 ``create_project -force``。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

_IS_JUNCTION = getattr(os.path, "isjunction", None)

_RE_DIR_ARG_FLAG = re.compile(
    r"^--?(?:out|output|build|proj|project|work|target)?[_-]?dir$|^-[oO]$",
    re.IGNORECASE,
)
_RE_SAFE_STASH = re.compile(
    r"file\s+rename\b[^\n;]*\.srcs[^\n;]*vmcp_preserve_|"
    r"vmcp_preserve_[^\n;]*\n[\s\S]{0,200}?file\s+rename\b",
    re.IGNORECASE,
)
_VALUE_FLAGS = frozenset({"-part", "-name"})
_FORCE_FLAGS = frozenset({"-f", "-fo", "-for", "-forc", "-force"})
_BOOL_FLAGS = _FORCE_FLAGS | frozenset({"-in_memory", "-ip", "-quiet", "-verbose"})
# 这些控制流命令内部的花括号块可包含子命令（proc 体排除，因 proc 只是定义而非立即执行）
_BLOCK_COMMANDS = frozenset({
    "if",
    "else",
    "elseif",
    "catch",
    "foreach",
    "for",
    "while",
    "switch",
    "try",
    "finally",
    "eval",
    "namespace",
    "proc",
})


@dataclass(frozen=True)
class DestructiveCreateProjectHit:
    """命中破坏性 create_project -force 风险时的结构化诊断。"""

    command: str
    srcs_dirs: tuple[Path, ...]
    sample_files: tuple[str, ...]
    reason: str

    def format_error(self) -> str:
        dirs_text = ", ".join(str(p) for p in self.srcs_dirs[:3])
        samples = (
            f"（含 {', '.join(self.sample_files[:4])} 等文件）"
            if self.sample_files
            else ""
        )
        return (
            "[GUARD] 已拦截高危 create_project -force：Vivado 执行 "
            "`create_project ... -force` 会静默清空整个 `<PRJ>.srcs/` 源码目录且无任何警告！\n"
            f"受威胁目录: {dirs_text}{samples}\n"
            f"命中命令: {self.command[:180]}\n"
            "安全替代方案：\n"
            "  1. 已有 .xpr 时改用 open_project；\n"
            "  2. 已有 .srcs/ 需补建 .xpr 时，使用 scaffold_vivado_project(..., "
            "allow_existing_dir=True, create_xpr=True)\n"
            "     或先同盘原子改名暂存 .srcs 再 create_project；\n"
            "  3. 临时派生/变体构建请将 -out_dir 指向独立空目录，勿指向工程根；\n"
            "  4. 若已确认目标 .srcs 确属可丢弃产物并必须强行覆盖，"
            "请显式传 allow_destructive_create_project=True。"
        )


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    if _IS_JUNCTION is not None:
        try:
            return bool(_IS_JUNCTION(path))
        except OSError:
            return False
    return False


def _strip_comments_and_join_continuations(tcl_text: str) -> str:
    text = (tcl_text or "").lstrip("\ufeff")
    joined = re.sub(r"\\\r?\n[ \t]*", " ", text)
    kept_lines: list[str] = []
    for raw in joined.splitlines():
        if raw.lstrip().startswith("#"):
            continue
        kept_lines.append(raw)
    return "\n".join(kept_lines)


def _split_top_level_statements(code: str) -> list[str]:
    """按顶层换行与分号切分 Tcl 语句，尊重 {...} / [...] / "..." 配对。"""
    stmts: list[str] = []
    buf: list[str] = []
    brace_depth = 0
    bracket_depth = 0
    in_quote = False
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        if ch == "\\" and i + 1 < n and brace_depth == 0:
            buf.append(ch)
            buf.append(code[i + 1])
            i += 2
            continue
        if in_quote:
            buf.append(ch)
            if ch == '"':
                in_quote = False
            i += 1
            continue
        if ch == '"' and brace_depth == 0:
            in_quote = True
            buf.append(ch)
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "}":
            if brace_depth > 0:
                brace_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == "[" and brace_depth == 0:
            bracket_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "]" and brace_depth == 0:
            if bracket_depth > 0:
                bracket_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch in ("\n", "\r", ";") and brace_depth == 0 and bracket_depth == 0:
            stmt = "".join(buf).strip()
            if stmt and not stmt.startswith("#"):
                stmts.append(stmt)
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail and not tail.startswith("#"):
        stmts.append(tail)
    return stmts


def _tokenize_tcl_cmd(cmd: str) -> list[tuple[str, str]]:
    """轻量 Tcl 词法拆分，返回 (token_text, kind) 列表，kind 为 bare/brace/quote/bracket。"""
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(cmd)
    while i < n:
        while i < n and cmd[i].isspace():
            i += 1
        if i >= n:
            break
        ch = cmd[i]
        if ch == "{":
            depth = 1
            start = i + 1
            i += 1
            while i < n and depth > 0:
                if cmd[i] == "{":
                    depth += 1
                elif cmd[i] == "}":
                    depth -= 1
                i += 1
            tokens.append((cmd[start : i - 1 if depth == 0 else i], "brace"))
        elif ch == "[":
            depth = 1
            start = i
            i += 1
            while i < n and depth > 0:
                if cmd[i] == "[":
                    depth += 1
                elif cmd[i] == "]":
                    depth -= 1
                i += 1
            tokens.append((cmd[start:i], "bracket"))
        elif ch == '"':
            i += 1
            buf: list[str] = []
            while i < n and cmd[i] != '"':
                if cmd[i] == "\\" and i + 1 < n:
                    buf.append(cmd[i + 1])
                    i += 2
                else:
                    buf.append(cmd[i])
                    i += 1
            if i < n and cmd[i] == '"':
                i += 1
            tokens.append(("".join(buf), "quote"))
        else:
            start = i
            while i < n and not cmd[i].isspace():
                i += 1
            tokens.append((cmd[start:i], "bare"))
    return tokens


def _walk_tcl_commands(code: str, *, max_depth: int = 8) -> list[tuple[str, list[tuple[str, str]]]]:
    """递归提取所有可执行的 Tcl 语句（含 if/catch/foreach/proc/namespace 体内的语句）。"""
    if max_depth <= 0:
        return []
    found: list[tuple[str, list[tuple[str, str]]]] = []
    for stmt in _split_top_level_statements(code):
        tokens = _tokenize_tcl_cmd(stmt)
        if not tokens:
            continue
        head = tokens[0][0].lstrip(":").lower()
        found.append((stmt, tokens))
        if head in _BLOCK_COMMANDS:
            # 跳过 proc 的参数列表（第 3 个 token），展开其函数体（第 4 个 token）
            start_idx = 3 if head == "proc" else 1
            for tok_text, kind in tokens[start_idx:]:
                if kind == "brace" and tok_text.strip():
                    found.extend(_walk_tcl_commands(tok_text, max_depth=max_depth - 1))
    return found


def _is_dynamic_tcl_token(token: str, kind: str) -> bool:
    if kind == "bracket":
        return True
    return "$" in token or "[" in token or "]" in token


def _parse_create_project_args(
    tokens: list[tuple[str, str]],
) -> tuple[bool, bool, str | None, str | None, str]:
    """解析 create_project 参数。

    返回 ``(has_force, is_in_memory, raw_name, raw_dir, dir_kind)``。
    """
    has_force = False
    is_in_memory = False
    pos: list[tuple[str, str]] = []
    name_opt: tuple[str, str] | None = None
    i = 1
    while i < len(tokens):
        tok, kind = tokens[i]
        low = tok.lower()
        if kind == "bare" and low in _VALUE_FLAGS:
            if low == "-name" and i + 1 < len(tokens):
                name_opt = tokens[i + 1]
            i += 2
            continue
        if kind == "bare" and low == "-in_memory":
            is_in_memory = True
            i += 1
            continue
        if kind == "bare" and low in _FORCE_FLAGS:
            has_force = True
            i += 1
            continue
        if kind == "bare" and (low in _BOOL_FLAGS or tok.startswith("-")):
            i += 1
            continue
        pos.append((tok, kind))
        i += 1

    if name_opt is not None:
        raw_name = name_opt[0]
        raw_dir, dir_kind = pos[0] if pos else (None, "bare")
    else:
        raw_name = pos[0][0] if len(pos) >= 1 else None
        raw_dir, dir_kind = pos[1] if len(pos) >= 2 else (None, "bare")
    return has_force, is_in_memory, raw_name, raw_dir, dir_kind


def _sample_srcs_files(
    srcs_dir: Path, *, max_samples: int = 5, max_walk: int = 80
) -> list[str]:
    """快速探测 .srcs 目录是否非空并返回少量相对样例文件名。"""
    if not srcs_dir.is_dir() or _is_link_or_junction(srcs_dir):
        return []
    samples: list[str] = []
    stack: list[Path] = [srcs_dir]
    visited = 0
    while stack and visited < max_walk and len(samples) < max_samples:
        cur = stack.pop()
        if _is_link_or_junction(cur):
            continue
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if entry.is_symlink():
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    rel = Path(entry.path).relative_to(srcs_dir).as_posix()
                    samples.append(rel)
                    if len(samples) >= max_samples:
                        break
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
            except (OSError, ValueError):
                continue
            if visited >= max_walk:
                break
    return samples


def _find_nonempty_srcs_in_dir(
    target_dir: Path,
    *,
    expected_name: str | None = None,
    skip_if_matching_xpr: bool = False,
) -> tuple[list[Path], list[str]]:
    """检查目标目录中受威胁的非空 *.srcs 目录。"""
    if not target_dir.is_dir() or _is_link_or_junction(target_dir):
        return [], []
    candidates: list[Path] = []
    if expected_name:
        cand = target_dir / f"{expected_name}.srcs"
        if cand.is_dir() and not _is_link_or_junction(cand):
            candidates.append(cand)
    else:
        try:
            for entry in sorted(target_dir.iterdir(), key=lambda p: p.name.lower()):
                if (
                    entry.is_dir()
                    and not _is_link_or_junction(entry)
                    and entry.name.lower().endswith(".srcs")
                ):
                    candidates.append(entry)
        except OSError:
            return [], []

    threatened: list[Path] = []
    samples: list[str] = []
    for srcs in candidates:
        stem = srcs.name[:-5]
        if skip_if_matching_xpr and (target_dir / f"{stem}.xpr").is_file():
            continue
        found = _sample_srcs_files(srcs)
        if found:
            threatened.append(srcs)
            for item in found:
                if len(samples) < 5:
                    samples.append(item)
    return threatened, samples


def extract_tcl_arg_dirs(
    tcl_args: Iterable[str] | None, *, base_cwd: Path | None = None
) -> tuple[list[Path], bool]:
    """从 tcl_args 提取目录候选；返回 ``(dirs, has_explicit_dir_flag)``。"""
    args = [str(a).strip() for a in (tcl_args or []) if str(a).strip()]
    dirs: list[Path] = []
    seen: set[str] = set()
    has_explicit_flag = False

    def _add(raw: str) -> None:
        if not raw or raw.startswith("-"):
            return
        try:
            p = Path(raw).expanduser()
            if not p.is_absolute() and base_cwd is not None:
                p = base_cwd / p
            resolved = p.resolve()
        except OSError:
            return
        key = os.path.normcase(os.path.normpath(str(resolved)))
        if key not in seen:
            seen.add(key)
            dirs.append(resolved)

    i = 0
    while i < len(args):
        tok = args[i]
        if _RE_DIR_ARG_FLAG.match(tok):
            has_explicit_flag = True
            if i + 1 < len(args):
                _add(args[i + 1])
                i += 2
                continue
        elif "=" in tok:
            flag, val = tok.split("=", 1)
            if _RE_DIR_ARG_FLAG.match(flag):
                has_explicit_flag = True
                _add(val)
                i += 1
                continue
        if not tok.startswith("-") and (
            "/" in tok or "\\" in tok or (len(tok) >= 2 and tok[1] == ":")
        ):
            try:
                p = Path(tok).expanduser()
                if not p.is_absolute() and base_cwd is not None:
                    p = base_cwd / p
                if p.is_dir():
                    _add(tok)
            except OSError:
                pass
        i += 1
    return dirs, has_explicit_flag


def check_destructive_create_project(
    tcl_text: str,
    *,
    cwd: Path | None = None,
    output_dir: Path | None = None,
    tcl_args: list[str] | None = None,
) -> DestructiveCreateProjectHit | None:
    """检查待执行 Tcl 是否含可能清空已有非空 *.srcs/ 的 create_project -force。

    以下情况安全放行：
    - 无 ``create_project`` 或不含 ``-force`` 或含 ``-in_memory``；
    - 脚本本身包含 ``vmcp_preserve_`` 原子暂存保树逻辑；
    - 目标目录无非空 ``*.srcs/``（如干净临时构建目录 ``scripts/build/x32``）；
    - 脚本同时含 ``open_project`` 分支且目标目录对应 ``<PRJ>.xpr`` 已存在（走打开分支）。
    """
    if not tcl_text or "create_project" not in tcl_text:
        return None
    cleaned = _strip_comments_and_join_continuations(tcl_text)
    if _RE_SAFE_STASH.search(cleaned):
        return None

    all_cmds = _walk_tcl_commands(cleaned)
    create_cmds = [
        (stmt, toks)
        for stmt, toks in all_cmds
        if toks and toks[0][0].lstrip(":").lower() == "create_project"
    ]
    if not create_cmds:
        return None

    has_open = any(
        toks and toks[0][0].lstrip(":").lower() == "open_project"
        for _, toks in all_cmds
    )
    arg_dirs, has_explicit_dir_flag = extract_tcl_arg_dirs(tcl_args, base_cwd=cwd)

    for stmt, toks in create_cmds:
        has_force, is_in_memory, raw_name, raw_dir, dir_kind = _parse_create_project_args(toks)
        if is_in_memory or not has_force:
            continue

        expected_name = (
            raw_name
            if (raw_name and not _is_dynamic_tcl_token(raw_name, "bare"))
            else None
        )

        candidate_dirs: list[Path] = []
        if raw_dir is None:
            if cwd is not None:
                candidate_dirs.append(cwd)
        elif raw_dir in {".", "./", ".\\"} or re.fullmatch(r"\[\s*pwd\s*\]", raw_dir):
            if cwd is not None:
                candidate_dirs.append(cwd)
        elif not _is_dynamic_tcl_token(raw_dir, dir_kind):
            p = Path(raw_dir).expanduser()
            if not p.is_absolute() and cwd is not None:
                p = cwd / p
            candidate_dirs.append(Path(os.path.normpath(os.path.abspath(p))))
        else:
            candidate_dirs.extend(arg_dirs)
            if output_dir is not None:
                candidate_dirs.append(output_dir)
            if cwd is not None and not has_explicit_dir_flag:
                candidate_dirs.append(cwd)

        seen_dirs: set[str] = set()
        for cdir in candidate_dirs:
            key = os.path.normcase(os.path.normpath(str(cdir)))
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            threatened, samples = _find_nonempty_srcs_in_dir(
                cdir,
                expected_name=expected_name,
                skip_if_matching_xpr=has_open,
            )
            if threatened:
                return DestructiveCreateProjectHit(
                    command=stmt,
                    srcs_dirs=tuple(threatened),
                    sample_files=tuple(samples),
                    reason=(
                        "create_project -force 目标目录已存在非空 .srcs 源码树，"
                        "继续执行会被 Vivado 静默清空"
                    ),
                )
    return None

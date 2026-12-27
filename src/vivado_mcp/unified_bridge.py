"""Unified workbench bridge: loopback `/vitis-api/*` proxy & delta `board_bundle` sync.

Strictly enforces loopback-only target URLs (`127.0.0.1:<port>` / `localhost:<port>`),
so UU Remote port forwarding works safely without exposing any LAN/public sockets.
"""

from __future__ import annotations

import base64
import ctypes
import gzip
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from vivado_mcp.project_layout import user_cache_root

_TARGETS_LOCK = threading.Lock()
_LOCAL_ENSURE_LOCK = threading.Lock()
_BROWSE_LOCK = threading.Lock()
_TARGET_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_BUNDLE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_ALLOWED_PROXY_PATHS = frozenset(
    {
        "/api/health",
        "/api/state",
        "/api/action",
        "/api/bundle/manifest",
        "/api/bundle/sync",
    }
)
_MAX_SYNC_FILES = 64
_MAX_LOCAL_FILE_BYTES = 64 * 1024 * 1024
_MAX_NOTES_SYNC_BYTES = 64 * 1024
_BUNDLE_ARTIFACT_KEYS = ("bitstream", "probes", "elf", "app_bin", "qspi_image")
_AUTO_ARTIFACT_EXTS = frozenset({".bit", ".pdi", ".ltx", ".elf", ".bin"})
_DEFAULT_NOTES_CANDIDATES = ("README.md", "BUNDLE_NOTES.md", "NOTES.md")
_DEFAULT_LOCAL_URL = "http://127.0.0.1:18766"
DEFAULT_BOARD_PORT = 18767


def default_targets_store_path() -> Path:
    return user_cache_root() / "deployment_targets.json"


def validate_loopback_target_url(raw_url: str) -> tuple[str, str, int]:
    """Validate and normalize a loopback-only HTTP base URL (`http://127.0.0.1:<port>`)."""
    text = str(raw_url or "").strip().rstrip("/")
    parsed = urlsplit(text)
    if parsed.scheme != "http":
        raise ValueError("部署目标 URL 仅支持 http://127.0.0.1:<port> 或 http://localhost:<port>。")
    if parsed.username or parsed.password:
        raise ValueError("部署目标 URL 不允许包含用户名或密码。")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("部署目标 URL 不能包含子路径、查询参数或锚点。")
    host = (parsed.hostname or "").casefold()
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("出于安全限制，部署目标仅允许回环地址（127.0.0.1 / localhost）。")
    if parsed.port is None or not (1024 <= parsed.port <= 65535):
        raise ValueError("部署目标 URL 必须指定 1024..65535 之间的端口。")
    norm_host = "127.0.0.1"
    return f"http://{norm_host}:{parsed.port}", norm_host, int(parsed.port)


def _builtin_local_target() -> dict[str, Any]:
    return {
        "id": "local",
        "label": "本机直连 (127.0.0.1:18766)",
        "url": _DEFAULT_LOCAL_URL,
        "mode": "local",
        "token": "",
        "builtin": True,
    }


def _load_targets_raw(store_path: Path | None = None) -> dict[str, Any]:
    path = store_path or default_targets_store_path()
    with _TARGETS_LOCK:
        if not path.is_file():
            return {"version": 1, "active_id": "local", "targets": [_builtin_local_target()]}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "active_id": "local", "targets": [_builtin_local_target()]}
        if not isinstance(data, dict):
            return {"version": 1, "active_id": "local", "targets": [_builtin_local_target()]}
        raw_list = data.get("targets") if isinstance(data.get("targets"), list) else []
        targets: list[dict[str, Any]] = [_builtin_local_target()]
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "").strip()
            if not tid or tid == "local" or not _TARGET_ID_RE.fullmatch(tid):
                continue
            try:
                norm_url, _, _ = validate_loopback_target_url(str(item.get("url") or ""))
            except ValueError:
                continue
            targets.append(
                {
                    "id": tid,
                    "label": str(item.get("label") or tid)[:64],
                    "url": norm_url,
                    "mode": str(item.get("mode") or "field_edge"),
                    "token": str(item.get("token") or ""),
                    "builtin": False,
                }
            )
        active_id = str(data.get("active_id") or "local").strip()
        if not any(t["id"] == active_id for t in targets):
            active_id = "local"
        return {"version": 1, "active_id": active_id, "targets": targets}


def _save_targets_raw(data: dict[str, Any], store_path: Path | None = None) -> None:
    path = store_path or default_targets_store_path()
    with _TARGETS_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def _public_target(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item["id"],
        "label": item["label"],
        "url": item["url"],
        "mode": item["mode"],
        "builtin": bool(item.get("builtin", False)),
        "has_token": bool(item.get("token")),
    }


def list_deployment_targets(store_path: Path | None = None) -> dict[str, Any]:
    data = _load_targets_raw(store_path)
    return {
        "active_id": data["active_id"],
        "targets": [_public_target(t) for t in data["targets"]],
    }


def get_target(target_id: str | None = None, *, store_path: Path | None = None) -> dict[str, Any]:
    data = _load_targets_raw(store_path)
    want = (target_id or "").strip() or data["active_id"]
    for item in data["targets"]:
        if item["id"] == want:
            return dict(item)
    raise ValueError(f"未找到部署目标：{want!r}")


def set_active_target(target_id: str, *, store_path: Path | None = None) -> dict[str, Any]:
    data = _load_targets_raw(store_path)
    want = str(target_id or "").strip()
    if not any(t["id"] == want for t in data["targets"]):
        raise ValueError(f"未找到部署目标：{want!r}")
    data["active_id"] = want
    _save_targets_raw(data, store_path)
    return list_deployment_targets(store_path)


def upsert_deployment_target(
    *,
    target_id: str,
    label: str,
    url: str,
    token: str = "",
    mode: str = "field_edge",
    store_path: Path | None = None,
) -> dict[str, Any]:
    tid = str(target_id or "").strip()
    if not _TARGET_ID_RE.fullmatch(tid) or tid == "local":
        raise ValueError("target_id 仅允许字母/数字/._-（1..48 位），且不能覆盖 builtin local。")
    norm_url, _, _ = validate_loopback_target_url(url)
    clean_label = str(label or tid).strip()[:64] or tid
    eff_mode = mode if mode in {"local", "field_edge"} else "field_edge"
    data = _load_targets_raw(store_path)
    replaced = False
    for idx, item in enumerate(data["targets"]):
        if item["id"] == tid:
            keep_tok = token if token != "" else item.get("token", "")
            data["targets"][idx] = {
                "id": tid,
                "label": clean_label,
                "url": norm_url,
                "mode": eff_mode,
                "token": keep_tok,
                "builtin": False,
            }
            replaced = True
            break
    if not replaced:
        data["targets"].append(
            {
                "id": tid,
                "label": clean_label,
                "url": norm_url,
                "mode": eff_mode,
                "token": str(token or ""),
                "builtin": False,
            }
        )
    _save_targets_raw(data, store_path)
    return list_deployment_targets(store_path)


def delete_deployment_target(target_id: str, *, store_path: Path | None = None) -> dict[str, Any]:
    tid = str(target_id or "").strip()
    if tid == "local":
        raise ValueError("不能删除内置本机目标 local。")
    data = _load_targets_raw(store_path)
    before = len(data["targets"])
    data["targets"] = [t for t in data["targets"] if t["id"] != tid]
    if len(data["targets"]) == before:
        raise ValueError(f"未找到部署目标：{tid!r}")
    if data["active_id"] == tid:
        data["active_id"] = "local"
    _save_targets_raw(data, store_path)
    return list_deployment_targets(store_path)


def proxy_vitis_request(
    target: dict[str, Any],
    method: str,
    subpath: str,
    *,
    query: str = "",
    body: bytes | None = None,
    timeout: float = 45.0,
) -> tuple[int, bytes, str]:
    """Forward an allowlisted HTTP call to a loopback Vitis Console or UU-mapped Field Agent."""
    if subpath not in _ALLOWED_PROXY_PATHS:
        msg = json.dumps({"error": f"不支持的代理路径：{subpath}"}, ensure_ascii=False)
        return 404, msg.encode("utf-8"), "application/json; charset=utf-8"
    _, host, port = validate_loopback_target_url(str(target.get("url") or _DEFAULT_LOCAL_URL))
    path_with_qs = f"{subpath}?{query}" if query else subpath
    headers: dict[str, str] = {
        "Host": f"{host}:{port}",
        "Origin": f"http://{host}:{port}",
        "Accept": "application/json",
    }
    tok = str(target.get("token") or "").strip()
    if tok:
        headers["X-Otter-Token"] = tok
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body))
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request(method.upper(), path_with_qs, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            ctype = resp.getheader("Content-Type") or "application/json; charset=utf-8"
            return int(resp.status), raw, ctype
        finally:
            conn.close()
    except (OSError, http.client.HTTPException) as exc:
        payload = {
            "offline": True,
            "target_id": target.get("id", "local"),
            "target_url": target.get("url", ""),
            "error": f"目标服务未连接（{target.get('url', '')}）：{exc}",
        }
        return (
            503,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_contained_bundle_file(root: Path, rel: str) -> tuple[str, Path] | None:
    if not isinstance(rel, str) or not rel.strip() or "\x00" in rel:
        raise ValueError(f"非法的包内相对路径：{rel!r}")
    norm = rel.strip().replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"部署包仅允许相对路径：{rel!r}")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts):
        raise ValueError(f"部署包路径不允许越界：{rel!r}")
    candidate = root.joinpath(*parts)
    if not candidate.exists() and not candidate.is_symlink():
        return None
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"部署包路径逃逸出目录：{rel!r}")
    if not resolved.is_file():
        return None
    return "/".join(parts), resolved


def _collect_local_bundle_files(bundle_dir: Path) -> tuple[str, dict[str, Path]]:
    """Collect ONLY allowlisted `otter.board_bundle.v1` files (stray files ignored)."""
    root = bundle_dir.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"本地部署包目录不存在：{bundle_dir}")
    name = root.name
    files: dict[str, Path] = {}
    manifest_p = root / "board_bundle.json"
    mdata: dict[str, Any] | None = None
    if manifest_p.is_file():
        files["board_bundle.json"] = manifest_p
        try:
            loaded = json.loads(manifest_p.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                mdata = loaded
                if isinstance(loaded.get("name"), str) and loaded["name"].strip():
                    name = loaded["name"].strip()
        except (OSError, json.JSONDecodeError):
            mdata = None

    use_declared_arts = mdata is not None and isinstance(mdata.get("artifacts"), dict)
    if use_declared_arts:
        raw_arts = mdata["artifacts"]  # type: ignore[index]
        for key in _BUNDLE_ARTIFACT_KEYS:
            rel = raw_arts.get(key)
            if not isinstance(rel, str) or not rel.strip():
                continue
            item = _resolve_contained_bundle_file(root, rel)
            if item is not None:
                files[item[0]] = item[1]
    else:
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file() or entry.name.endswith(".tmp"):
                continue
            if entry.suffix.lower() in _AUTO_ARTIFACT_EXTS:
                files[entry.name] = entry
            if len(files) >= _MAX_SYNC_FILES:
                break

    # Include optional notes file ONLY when <= 64 KiB.
    raw_notes_file = mdata.get("notes_file") if mdata is not None else None
    if isinstance(raw_notes_file, str) and raw_notes_file.strip():
        note_item = _resolve_contained_bundle_file(root, raw_notes_file)
        if note_item is not None and note_item[1].stat().st_size <= _MAX_NOTES_SYNC_BYTES:
            files[note_item[0]] = note_item[1]
    else:
        for cname in _DEFAULT_NOTES_CANDIDATES:
            cand = root / cname
            if cand.is_file() and cand.stat().st_size <= _MAX_NOTES_SYNC_BYTES:
                files[cname] = cand
                break

    return name, files


def delta_sync_bundle_to_target(
    bundle_dir: str | Path,
    target: dict[str, Any],
    *,
    bundle_name: str = "",
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Compare SHA-256 against target manifest and push only changed files (gzipped)."""
    t0 = time.monotonic()
    inferred_name, local_files = _collect_local_bundle_files(Path(bundle_dir))
    eff_name = (bundle_name or inferred_name).strip()
    if not _BUNDLE_NAME_RE.fullmatch(eff_name) or eff_name in {".", ".."}:
        raise ValueError(f"非法的部署包名称：{eff_name!r}")

    status_m, raw_m, _ = proxy_vitis_request(
        target,
        "GET",
        "/api/bundle/manifest",
        query=f"name={quote(eff_name)}",
        timeout=30.0,
    )
    if status_m != 200:
        detail = raw_m.decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"获取远端部署包清单失败（HTTP {status_m}）：{detail}")
    remote_manifest = json.loads(raw_m.decode("utf-8"))
    remote_files = remote_manifest.get("files") if isinstance(remote_manifest, dict) else {}
    if not isinstance(remote_files, dict):
        remote_files = {}

    skipped: list[str] = []
    to_send: list[dict[str, Any]] = []
    raw_bytes_total = 0
    gz_bytes_total = 0
    for rel_posix, full_path in sorted(local_files.items()):
        size = full_path.stat().st_size
        if size > _MAX_LOCAL_FILE_BYTES:
            raise ValueError(f"文件 {rel_posix} 超过 64 MiB 同步上限。")
        sha = _sha256_file(full_path)
        rem_info = remote_files.get(rel_posix)
        if (
            isinstance(rem_info, dict)
            and str(rem_info.get("sha256") or "").casefold() == sha.casefold()
            and int(rem_info.get("size") or -1) == int(size)
        ):
            skipped.append(rel_posix)
            continue
        data = full_path.read_bytes()
        gz = gzip.compress(data, compresslevel=6)
        raw_bytes_total += len(data)
        gz_bytes_total += len(gz)
        to_send.append(
            {
                "path": rel_posix,
                "gzip_b64": base64.b64encode(gz).decode("ascii"),
                "sha256": sha,
            }
        )

    remote_dir = str(remote_manifest.get("bundle_dir") or "")
    remote_bundle = None
    if to_send:
        sync_body = json.dumps({"name": eff_name, "files": to_send}).encode("utf-8")
        st_s, raw_s, _ = proxy_vitis_request(
            target,
            "POST",
            "/api/bundle/sync",
            body=sync_body,
            timeout=timeout,
        )
        if st_s != 200:
            detail = raw_s.decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"增量同步部署包失败（HTTP {st_s}）：{detail}")
        sync_res = json.loads(raw_s.decode("utf-8"))
        remote_dir = str(sync_res.get("bundle_dir") or remote_dir)
        remote_bundle = sync_res.get("bundle")

    elapsed = round(max(0.0, time.monotonic() - t0), 2)
    return {
        "ok": True,
        "bundle_name": eff_name,
        "target_id": target.get("id", "local"),
        "synced_files": [item["path"] for item in to_send],
        "skipped_files": skipped,
        "raw_bytes": raw_bytes_total,
        "compressed_bytes": gz_bytes_total,
        "elapsed_sec": elapsed,
        "remote_bundle_dir": remote_dir,
        "bundle": remote_bundle,
    }


def _resolve_dialog_initial_dir(raw_path: str) -> str:
    text = str(raw_path or "").strip().strip('"')
    if text:
        try:
            p = Path(text).expanduser()
            if p.is_dir():
                return str(p.resolve())
            if p.parent.is_dir():
                return str(p.parent.resolve())
        except OSError:
            pass
    return str(Path.home())


@contextmanager
def _per_monitor_dpi_v2() -> Iterator[None]:
    """Enable Per-Monitor DPI v2 for native file/folder dialogs on Windows HiDPI screens."""
    if sys.platform != "win32":
        yield
        return
    prev = None
    set_thread_dpi = None
    try:
        user32 = ctypes.windll.user32
        try:
            proc_fn = user32.SetProcessDpiAwarenessContext
            proc_fn.argtypes = [ctypes.c_void_p]
            proc_fn.restype = ctypes.c_int
            proc_fn(ctypes.c_void_p(-4))
        except Exception:
            pass
        set_thread_dpi = user32.SetThreadDpiAwarenessContext
        set_thread_dpi.argtypes = [ctypes.c_void_p]
        set_thread_dpi.restype = ctypes.c_void_p
        prev = set_thread_dpi(ctypes.c_void_p(-4))
    except Exception:
        prev = None
        set_thread_dpi = None
    try:
        yield
    finally:
        if prev and set_thread_dpi is not None:
            try:
                set_thread_dpi(ctypes.c_void_p(prev))
            except Exception:
                pass


_FILE_FILTER_PRESETS: dict[str, list[tuple[str, str]]] = {
    "bit": [("FPGA 比特流 (*.bit)", "*.bit"), ("所有文件 (*.*)", "*.*")],
    "ltx": [("硬件探针 (*.ltx)", "*.ltx"), ("所有文件 (*.*)", "*.*")],
    "app": [
        ("固件程序 (*.elf;*.bin)", "*.elf;*.bin"),
        ("ELF 程序 (*.elf)", "*.elf"),
        ("裸镜像 (*.bin)", "*.bin"),
        ("所有文件 (*.*)", "*.*"),
    ],
    "wave": [("ILA 波形 (*.vcd;*.csv)", "*.vcd;*.csv"), ("所有文件 (*.*)", "*.*")],
}


def _file_filters_for_kind(filter_kind: str) -> list[tuple[str, str]]:
    key = str(filter_kind or "").strip().lower()
    return list(_FILE_FILTER_PRESETS.get(key) or [("所有文件 (*.*)", "*.*")])


def _create_com_dialog(
    ole32: Any,
    shell32: Any,
    initial_dir: str,
    title: str,
    *,
    pick_folders: bool = True,
    file_filters: list[tuple[str, str]] | None = None,
) -> tuple[Any, Any]:
    """Create and configure a Win32 COM IFileOpenDialog for folder or file picking."""
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _COMDLG_FILTERSPEC(ctypes.Structure):
        _fields_ = [
            ("pszName", wintypes.LPCWSTR),
            ("pszSpec", wintypes.LPCWSTR),
        ]

    def _vfn(ptr: Any, idx: int, restype: Any, *argtypes: Any) -> Any:
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[idx])

    clsid_fod = _GUID(
        0xDC1C5A9C,
        0xE88A,
        0x4DDE,
        (ctypes.c_ubyte * 8)(0xA5, 0xA1, 0x60, 0xF8, 0x2A, 0x20, 0xAE, 0xF7),
    )
    iid_fod = _GUID(
        0xD57C7288,
        0xD4AD,
        0x4768,
        (ctypes.c_ubyte * 8)(0xBE, 0x02, 0x9D, 0x96, 0x95, 0x32, 0xD9, 0x60),
    )
    iid_item = _GUID(
        0x43826D1E,
        0xE718,
        0x42EE,
        (ctypes.c_ubyte * 8)(0xBC, 0x55, 0xA1, 0xE2, 0x61, 0xC3, 0x7B, 0xFE),
    )
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    dlg = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(
        ctypes.byref(clsid_fod), None, 1, ctypes.byref(iid_fod), ctypes.byref(dlg)
    )
    if hr != 0 or not dlg.value:
        raise OSError(f"CoCreateInstance(FileOpenDialog) failed: 0x{hr & 0xFFFFFFFF:08x}")
    opts = wintypes.DWORD(0)
    if _vfn(dlg, 10, ctypes.c_long, ctypes.POINTER(wintypes.DWORD))(dlg, ctypes.byref(opts)) == 0:
        if pick_folders:
            # FOS_PICKFOLDERS|FOS_FORCEFILESYSTEM|FOS_PATHMUSTEXIST|FOS_NOCHANGEDIR
            new_opts = opts.value | 0x20 | 0x40 | 0x800 | 0x8
        else:
            # FOS_FORCEFILESYSTEM|FOS_PATHMUSTEXIST|FOS_FILEMUSTEXIST|FOS_NOCHANGEDIR
            new_opts = opts.value | 0x40 | 0x800 | 0x1000 | 0x8
        _vfn(dlg, 9, ctypes.c_long, wintypes.DWORD)(dlg, new_opts)
    if not pick_folders and file_filters:
        specs = (_COMDLG_FILTERSPEC * len(file_filters))(
            *[_COMDLG_FILTERSPEC(str(name), str(pattern)) for name, pattern in file_filters]
        )
        # Keep specs alive for the duration of SetFileTypes call; Windows copies the strings.
        hr_ft = _vfn(
            dlg, 4, ctypes.c_long, wintypes.UINT, ctypes.POINTER(_COMDLG_FILTERSPEC)
        )(dlg, len(file_filters), specs)
        if hr_ft != 0:
            _vfn(dlg, 2, ctypes.c_ulong)(dlg)
            raise OSError(f"IFileDialog.SetFileTypes failed: 0x{hr_ft & 0xFFFFFFFF:08x}")
    default_title = "选择部署包目录" if pick_folders else "选择文件"
    _vfn(dlg, 17, ctypes.c_long, wintypes.LPCWSTR)(dlg, str(title or default_title))
    init_dir = _resolve_dialog_initial_dir(initial_dir)
    if init_dir:
        shell32.SHCreateItemFromParsingName.argtypes = [
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        shell32.SHCreateItemFromParsingName.restype = ctypes.c_long
        folder_item = ctypes.c_void_p()
        hr_f = shell32.SHCreateItemFromParsingName(
            init_dir, None, ctypes.byref(iid_item), ctypes.byref(folder_item)
        )
        if hr_f == 0 and folder_item.value:
            try:
                _vfn(dlg, 12, ctypes.c_long, ctypes.c_void_p)(dlg, folder_item)
            finally:
                _vfn(folder_item, 2, ctypes.c_ulong)(folder_item)
    return dlg, _vfn


def _create_com_folder_dialog(
    ole32: Any, shell32: Any, initial_dir: str, title: str
) -> tuple[Any, Any]:
    """Create and configure a Win32 COM IFileOpenDialog for folder picking."""
    return _create_com_dialog(ole32, shell32, initial_dir, title, pick_folders=True)


def _win32_pick_folder_sta(
    initial_dir: str,
    title: str,
    *,
    owner_hwnd: int = 0,
    pick_folders: bool = True,
    file_filters: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    from ctypes import wintypes

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    hr_init = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    if (hr_init & 0xFFFFFFFF) == 0x80010106:
        raise BlockingIOError("RPC_E_CHANGED_MODE")
    should_uninit = hr_init in (0, 1)
    dlg = None
    res_item = None
    vfn = None
    try:
        with _per_monitor_dpi_v2():
            dlg, vfn = _create_com_dialog(
                ole32,
                shell32,
                initial_dir,
                title,
                pick_folders=pick_folders,
                file_filters=file_filters,
            )
            user32.GetForegroundWindow.restype = wintypes.HWND
            hwnd = int(owner_hwnd or user32.GetForegroundWindow() or 0)
            hr_show = vfn(dlg, 3, ctypes.c_long, wintypes.HWND)(dlg, hwnd)
            if (hr_show & 0xFFFFFFFF) == 0x800704C7:  # ERROR_CANCELLED
                return {"cancelled": True, "path": ""}
            if hr_show != 0:
                raise OSError(f"IFileOpenDialog.Show failed: 0x{hr_show & 0xFFFFFFFF:08x}")
            res_item = ctypes.c_void_p()
            hr_res = vfn(dlg, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                dlg, ctypes.byref(res_item)
            )
            if hr_res != 0 or not res_item.value:
                raise OSError(f"IFileOpenDialog.GetResult failed: 0x{hr_res & 0xFFFFFFFF:08x}")
            out_name = ctypes.c_void_p()
            hr_name = vfn(
                res_item, 5, ctypes.c_long, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
            )(res_item, 0x80058000, ctypes.byref(out_name))
            if hr_name != 0 or not out_name.value:
                raise OSError(f"IShellItem.GetDisplayName failed: 0x{hr_name & 0xFFFFFFFF:08x}")
            try:
                selected = ctypes.wstring_at(out_name.value)
            finally:
                ole32.CoTaskMemFree(out_name)
            return {"cancelled": False, "path": str(Path(selected).expanduser().resolve())}
    finally:
        if res_item is not None and res_item.value and vfn is not None:
            vfn(res_item, 2, ctypes.c_ulong)(res_item)
        if dlg is not None and dlg.value and vfn is not None:
            vfn(dlg, 2, ctypes.c_ulong)(dlg)
        if should_uninit:
            ole32.CoUninitialize()


def _win32_pick_folder(
    initial_dir: str,
    title: str,
    *,
    owner_hwnd: int = 0,
    pick_folders: bool = True,
    file_filters: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    try:
        return _win32_pick_folder_sta(
            initial_dir,
            title,
            owner_hwnd=owner_hwnd,
            pick_folders=pick_folders,
            file_filters=file_filters,
        )
    except BlockingIOError:
        box: dict[str, Any] = {}

        def _worker() -> None:
            try:
                box["res"] = _win32_pick_folder_sta(
                    initial_dir,
                    title,
                    owner_hwnd=owner_hwnd,
                    pick_folders=pick_folders,
                    file_filters=file_filters,
                )
            except Exception as exc:
                box["err"] = exc

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join()
        if "err" in box:
            raise box["err"]
        return box["res"]


def browse_local_directory(
    initial_dir: str = "",
    *,
    title: str = "选择部署包目录 (board_bundle)",
    owner_hwnd: int = 0,
) -> dict[str, Any]:
    """Open native OS folder picker (fast Win32 COM IFileOpenDialog, Tk fallback)."""
    if not _BROWSE_LOCK.acquire(blocking=False):
        raise RuntimeError("文件夹选择对话框已打开，请先完成或取消当前选择。")
    try:
        if sys.platform == "win32":
            try:
                return _win32_pick_folder(initial_dir, title, owner_hwnd=owner_hwnd)
            except Exception:
                pass
        try:
            import tkinter as tk
            from tkinter import filedialog
        except Exception as exc:
            raise RuntimeError(f"当前 Python 环境不可用本机文件夹对话框：{exc}") from exc

        init_dir = _resolve_dialog_initial_dir(initial_dir)
        with _per_monitor_dpi_v2():
            root = tk.Tk()
            try:
                root.withdraw()
                try:
                    root.attributes("-topmost", True)
                except Exception:
                    pass
                root.update_idletasks()
                selected = filedialog.askdirectory(
                    parent=root,
                    title=str(title or "选择部署包目录 (board_bundle)"),
                    initialdir=init_dir,
                    mustexist=True,
                )
            finally:
                try:
                    root.destroy()
                except Exception:
                    pass
        if not selected:
            return {"cancelled": True, "path": ""}
        return {"cancelled": False, "path": str(Path(selected).expanduser().resolve())}
    finally:
        _BROWSE_LOCK.release()


def browse_local_file(
    initial_path: str = "",
    *,
    title: str = "选择文件",
    filter_kind: str = "",
    owner_hwnd: int = 0,
) -> dict[str, Any]:
    """Open native OS file picker (fast Win32 COM IFileOpenDialog, Tk fallback)."""
    if not _BROWSE_LOCK.acquire(blocking=False):
        raise RuntimeError("文件选择对话框已打开，请先完成或取消当前选择。")
    filters = _file_filters_for_kind(filter_kind)
    try:
        if sys.platform == "win32":
            try:
                return _win32_pick_folder(
                    initial_path,
                    title,
                    owner_hwnd=owner_hwnd,
                    pick_folders=False,
                    file_filters=filters,
                )
            except Exception:
                pass
        try:
            import tkinter as tk
            from tkinter import filedialog
        except Exception as exc:
            raise RuntimeError(f"当前 Python 环境不可用本机文件对话框：{exc}") from exc

        init_dir = _resolve_dialog_initial_dir(initial_path)
        tk_types = [(name, pattern.replace(";", " ")) for name, pattern in filters]
        with _per_monitor_dpi_v2():
            root = tk.Tk()
            try:
                root.withdraw()
                try:
                    root.attributes("-topmost", True)
                except Exception:
                    pass
                root.update_idletasks()
                selected = filedialog.askopenfilename(
                    parent=root,
                    title=str(title or "选择文件"),
                    initialdir=init_dir,
                    filetypes=tk_types,
                )
            finally:
                try:
                    root.destroy()
                except Exception:
                    pass
        if not selected:
            return {"cancelled": True, "path": ""}
        return {"cancelled": False, "path": str(Path(selected).expanduser().resolve())}
    finally:
        _BROWSE_LOCK.release()


def ensure_local_vitis_console(port: int = 18766, *, wait_sec: float = 8.0) -> dict[str, Any]:
    """Start sibling `otter-vitis` standalone console daemon on 127.0.0.1:18766 if offline."""
    target = {"id": "local", "url": f"http://127.0.0.1:{int(port)}", "token": ""}
    st, _, _ = proxy_vitis_request(target, "GET", "/api/health", timeout=0.6)
    if st == 200:
        return {"ok": True, "already_running": True, "url": target["url"]}
    with _LOCAL_ENSURE_LOCK:
        st, _, _ = proxy_vitis_request(target, "GET", "/api/health", timeout=0.6)
        if st == 200:
            return {"ok": True, "already_running": True, "url": target["url"]}
        repo_root = Path(__file__).resolve().parents[2]
        venv_scripts = repo_root.parent / "otter-vitis" / ".venv" / "Scripts"
        sibling_py = venv_scripts / "pythonw.exe"
        if not sibling_py.is_file():
            sibling_py = venv_scripts / "python.exe"
        if not sibling_py.is_file():
            sibling_py = repo_root.parent / "otter-vitis" / ".venv" / "bin" / "python"
        if not sibling_py.is_file():
            return {
                "ok": False,
                "error": "未找到同级 otter-vitis 运行环境，请先启动 otter-vitis console。",
            }
        creationflags = 0
        if sys.platform == "win32":
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        subprocess.Popen(
            [
                str(sibling_py),
                "-B",
                "-m",
                "vitis_mcp",
                "console",
                "--port",
                str(int(port)),
                "--daemon",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=tempfile.gettempdir(),
            env=env,
            creationflags=creationflags,
            close_fds=True,
        )
        deadline = time.monotonic() + max(0.5, wait_sec)
        while time.monotonic() < deadline:
            st, _, _ = proxy_vitis_request(target, "GET", "/api/health", timeout=0.5)
            if st == 200:
                return {"ok": True, "started": True, "url": target["url"]}
            time.sleep(0.25)
        return {"ok": False, "error": f"已尝试拉起 otter-vitis，但 {target['url']} 暂未就绪。"}


def _board_sibling_dir() -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root.parent / "otter-vitis"


def _probe_board_health(port: int, *, timeout: float = 0.4) -> bool:
    """Probe loopback ``127.0.0.1:<port>/api/health`` without any proxy."""
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        conn.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{int(port)}"})
        resp = conn.getresponse()
        resp.read(1024)
        return int(resp.status) == 200
    except (OSError, ValueError, TimeoutError, http.client.HTTPException):
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _open_board_url(url: str) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    webbrowser.open(url)


def _detached_spawn_kwargs(*, extra_flags: int = 0) -> dict[str, Any]:
    flags = extra_flags
    if sys.platform == "win32":
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        )
    return {
        "cwd": tempfile.gettempdir(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "creationflags": flags,
    }


def launch_otter_board(
    port: int = DEFAULT_BOARD_PORT,
    *,
    spawn_fn: Callable[..., Any] | None = None,
    open_url_fn: Callable[[str], Any] | None = None,
    sibling_dir: Path | None = None,
) -> dict[str, Any]:
    """Launch existing or sibling standalone Otter Board workbench on loopback."""
    if isinstance(port, bool):
        raise ValueError("端口必须是 1024-65535 之间的整数")
    try:
        port_num = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError("端口必须是 1024-65535 之间的整数") from exc
    if port_num < 1024 or port_num > 65535:
        raise ValueError("端口必须是 1024-65535 之间的整数")
    url = f"http://127.0.0.1:{port_num}/"
    if _probe_board_health(port_num):
        if open_url_fn is not None:
            open_url_fn(url)
        else:
            _open_board_url(url)
        return {
            "ok": True,
            "already_running": True,
            "url": url,
            "launched": "existing",
        }
    sibling = sibling_dir if sibling_dir is not None else _board_sibling_dir()
    spawn = spawn_fn or subprocess.Popen
    exe_path = sibling / "dist" / "Otter-Board.exe"
    if exe_path.is_file():
        try:
            spawn([str(exe_path), "--port", str(port_num)], **_detached_spawn_kwargs())
        except OSError as exc:
            return {"ok": False, "error": f"启动 Otter-Board.exe 失败：{exc}"}
        return {
            "ok": True,
            "started": True,
            "url": url,
            "launched": "exe",
            "path": str(exe_path),
        }
    venv = sibling / ".venv"
    candidates = (
        venv / "Scripts" / "pythonw.exe",
        venv / "Scripts" / "python.exe",
        venv / "bin" / "python",
    )
    py_path = next((p for p in candidates if p.is_file()), None)
    if py_path is not None:
        extra_flags = 0
        if sys.platform == "win32" and py_path.name.lower() == "python.exe":
            extra_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        kwargs = _detached_spawn_kwargs(extra_flags=extra_flags)
        kwargs["env"] = env
        try:
            spawn(
                [
                    str(py_path),
                    "-B",
                    "-m",
                    "vitis_mcp",
                    "board",
                    "--port",
                    str(port_num),
                ],
                **kwargs,
            )
        except OSError as exc:
            return {"ok": False, "error": f"启动 Otter Board 失败：{exc}"}
        return {
            "ok": True,
            "started": True,
            "url": url,
            "launched": "python",
            "path": str(py_path),
        }
    return {
        "ok": False,
        "error": "未找到同级 Otter-Board.exe 或 otter-vitis 运行环境。",
    }


_PINNED_BUNDLES_LOCK = threading.Lock()
_WAVEFORM_EXTS = frozenset({".csv", ".vcd"})


def default_pinned_bundles_path() -> Path:
    return user_cache_root() / "pinned_bundles.json"


def _load_pinned_bundles_raw(store_path: Path | None = None) -> list[dict[str, Any]]:
    path = store_path or default_pinned_bundles_path()
    with _PINNED_BUNDLES_LOCK:
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, list):
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in data:
            if not isinstance(item, dict):
                continue
            raw_dir = str(item.get("bundle_dir") or "").strip()
            if not raw_dir:
                continue
            key = os.path.normcase(raw_dir)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "bundle_dir": raw_dir,
                    "label": str(item.get("label") or Path(raw_dir).name)[:64],
                    "pinned_at": float(item.get("pinned_at") or 0.0),
                }
            )
        return out


def _save_pinned_bundles_raw(entries: list[dict[str, Any]], store_path: Path | None = None) -> None:
    path = store_path or default_pinned_bundles_path()
    with _PINNED_BUNDLES_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(entries[:30], ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def list_pinned_bundles(store_path: Path | None = None) -> list[dict[str, Any]]:
    entries = _load_pinned_bundles_raw(store_path)
    out: list[dict[str, Any]] = []
    for item in entries:
        p = Path(item["bundle_dir"])
        out.append({**item, "exists": p.is_dir()})
    return out


def pin_bundle_dir(
    bundle_dir: str, label: str = "", *, store_path: Path | None = None
) -> list[dict[str, Any]]:
    cleaned = str(bundle_dir or "").strip().strip('"')
    if not cleaned:
        raise ValueError("硬件包目录不能为空。")
    resolved = str(Path(cleaned).expanduser().resolve())
    p = Path(resolved)
    if not p.is_dir():
        raise FileNotFoundError(f"未找到硬件包目录：{resolved}")
    entries = _load_pinned_bundles_raw(store_path)
    key = os.path.normcase(resolved)
    entries = [e for e in entries if os.path.normcase(e["bundle_dir"]) != key]
    entries.insert(
        0,
        {
            "bundle_dir": resolved,
            "label": str(label or p.name).strip()[:64] or p.name,
            "pinned_at": time.time(),
        },
    )
    _save_pinned_bundles_raw(entries, store_path)
    return list_pinned_bundles(store_path)


def unpin_bundle_dir(bundle_dir: str, *, store_path: Path | None = None) -> list[dict[str, Any]]:
    cleaned = str(bundle_dir or "").strip().strip('"')
    if not cleaned:
        return list_pinned_bundles(store_path)
    key = os.path.normcase(str(Path(cleaned).expanduser()))
    raw_key = os.path.normcase(cleaned)
    entries = _load_pinned_bundles_raw(store_path)
    kept = [
        e
        for e in entries
        if os.path.normcase(e["bundle_dir"]) not in {key, raw_key}
    ]
    _save_pinned_bundles_raw(kept, store_path)
    return list_pinned_bundles(store_path)


def resolve_dropped_path(raw_path: str) -> dict[str, Any]:
    """Classify a native drag-and-dropped path as a hardware bundle folder or waveform file."""
    cleaned = str(raw_path or "").strip().strip('"')
    if not cleaned:
        raise ValueError("拖入路径为空。")
    p = Path(cleaned).expanduser().resolve()
    if p.is_dir():
        return {"kind": "bundle_dir", "bundle_dir": str(p), "name": p.name}
    if p.is_file():
        ext = p.suffix.casefold()
        if ext in _WAVEFORM_EXTS:
            return {"kind": "waveform", "path": str(p), "name": p.name}
        if ext in _AUTO_ARTIFACT_EXTS or p.name.casefold() == "board_bundle.json":
            return {"kind": "bundle_dir", "bundle_dir": str(p.parent), "name": p.parent.name}
        raise ValueError(
            f"暂不支持拖入该文件类型：{p.name}"
            "（请拖入硬件包文件夹或 .bit/.elf/.ltx/.csv/.vcd）"
        )
    raise FileNotFoundError(f"未找到路径：{p}")

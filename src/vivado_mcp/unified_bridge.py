"""Unified workbench bridge: loopback `/vitis-api/*` proxy & delta `board_bundle` sync.

Strictly enforces loopback-only target URLs (`127.0.0.1:<port>` / `localhost:<port>`),
so UU Remote port forwarding works safely without exposing any LAN/public sockets.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from vivado_mcp.project_layout import user_cache_root

_TARGETS_LOCK = threading.Lock()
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
_DEFAULT_LOCAL_URL = "http://127.0.0.1:18766"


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


def _collect_local_bundle_files(bundle_dir: Path) -> tuple[str, dict[str, Path]]:
    root = bundle_dir.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"本地部署包目录不存在：{bundle_dir}")
    name = root.name
    manifest_p = root / "board_bundle.json"
    if manifest_p.is_file():
        try:
            mdata = json.loads(manifest_p.read_text(encoding="utf-8-sig"))
            if isinstance(mdata, dict) and isinstance(mdata.get("name"), str) and mdata["name"]:
                name = mdata["name"].strip()
        except (OSError, json.JSONDecodeError):
            pass
    files: dict[str, Path] = {}
    for entry in sorted(root.rglob("*")):
        if not entry.is_file():
            continue
        rel = entry.relative_to(root)
        if len(rel.parts) > 2 or entry.name.endswith(".tmp"):
            continue
        if any(p in {".", ".."} for p in rel.parts):
            continue
        files[rel.as_posix()] = entry
        if len(files) >= _MAX_SYNC_FILES:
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


def ensure_local_vitis_console(port: int = 18766, *, wait_sec: float = 5.0) -> dict[str, Any]:
    """Start sibling `otter-vitis` standalone console daemon on 127.0.0.1:18766 if offline."""
    target = {"id": "local", "url": f"http://127.0.0.1:{int(port)}", "token": ""}
    st, _, _ = proxy_vitis_request(target, "GET", "/api/health", timeout=0.6)
    if st == 200:
        return {"ok": True, "already_running": True, "url": target["url"]}
    repo_root = Path(__file__).resolve().parents[2]
    sibling_py = repo_root.parent / "otter-vitis" / ".venv" / "Scripts" / "python.exe"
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
        [str(sibling_py), "-B", "-m", "vitis_mcp", "console", "--port", str(int(port)), "--daemon"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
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

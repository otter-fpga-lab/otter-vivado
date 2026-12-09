"""Stdlib-only thin stdio MCP proxy with active-session-safe hot reload.

Host clients (Antigravity / CodeBuddy / WorkBuddy / Codex / Claude Code) spawn
``python -B -m vivado_mcp`` once.  This lightweight proxy owns the stdio pipe
to the host and supervises a child worker ``python -B -m vivado_mcp --worker``.

When Python source files under ``vivado_mcp`` change (or the Console triggers
``reload_backend``), the proxy waits until:
  1. Zero JSON-RPC requests are in flight; AND
  2. The worker reports ``busy=False`` (no active Vivado GUI/Tcl session,
     running local batch build, active run monitor, or active debug service).

Only then does it gracefully stop the old worker, spawn a fresh worker
(restoring the Console HTTP port if active), replay the saved MCP
``initialize`` + ``notifications/initialized`` handshake, and notify the host
with ``notifications/tools/list_changed`` and
``notifications/resources/list_changed``.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO

ENV_PROXY_PID = "OTTER_MCP_PROXY_PID"
ENV_PROXY_STATE_FILE = "OTTER_MCP_PROXY_STATE_FILE"
ENV_PROXY_RELOAD_FILE = "OTTER_MCP_PROXY_RELOAD_FILE"
ENV_WATCH_ROOT = "OTTER_MCP_WATCH_ROOT"
ENV_LOADED_FP = "OTTER_MCP_LOADED_FP"
ENV_WORKER_GEN = "OTTER_MCP_WORKER_GEN"
ENV_RESTORE_CONSOLE_PORT = "OTTER_RESTORE_CONSOLE_PORT"
ENV_DIRECT = "OTTER_MCP_DIRECT"
ENV_AUTO_RELOAD = "OTTER_MCP_AUTO_RELOAD"

_DEFAULT_WATCH_ROOT = Path(__file__).resolve().parent


def compute_source_fingerprint(watch_root: Path | None = None) -> tuple[int, int]:
    """Return ``(max_mtime_ns, py_file_count)`` for ``*.py`` files under ``watch_root``."""
    root = watch_root or _DEFAULT_WATCH_ROOT
    max_mtime_ns = 0
    count = 0
    try:
        stack = [root]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        name = entry.name
                        if name == "__pycache__" or name.startswith("."):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif name.endswith(".py") and entry.is_file(follow_symlinks=False):
                                st = entry.stat(follow_symlinks=False)
                                count += 1
                                mns = int(st.st_mtime_ns)
                                if mns > max_mtime_ns:
                                    max_mtime_ns = mns
                        except OSError:
                            continue
            except OSError:
                continue
    except OSError:
        return (0, 0)
    return (max_mtime_ns, count)


def format_fingerprint(fp: tuple[int, int]) -> str:
    return f"{fp[0]}:{fp[1]}"


def _parse_fingerprint(raw: str) -> tuple[int, int] | None:
    text = raw.strip()
    if ":" not in text:
        return None
    left, right = text.split(":", 1)
    try:
        return (int(left), int(right))
    except ValueError:
        return None


_PROCESS_START_FP = compute_source_fingerprint(_DEFAULT_WATCH_ROOT)
_LAST_PROXY_STATE_LOCK = threading.Lock()
_LAST_PROXY_STATE_KEY: tuple[str, int, str, bool, str, int | None] | None = None


def default_proxy_runtime_dir() -> Path:
    """Return per-user writable directory for tiny proxy IPC state files."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        root = Path(base) / "otter-vivado" / "proxy"
    else:
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
        root = Path(base) / "otter-vivado" / "proxy"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.stem}-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def write_worker_proxy_state(
    *,
    busy: bool,
    busy_reason: str = "",
    console_port: int | None = None,
    force: bool = False,
) -> None:
    """Called by worker to publish active-session busy state & Console port to proxy.

    Deduplicates unchanged writes so idle workers perform zero disk I/O.
    """
    global _LAST_PROXY_STATE_KEY
    state_raw = os.environ.get(ENV_PROXY_STATE_FILE, "").strip()
    if not state_raw:
        return
    norm_port = (
        int(console_port) if isinstance(console_port, int) and console_port > 0 else None
    )
    norm_busy = bool(busy)
    norm_reason = str(busy_reason or "")
    pid = os.getpid()
    gen = os.environ.get(ENV_WORKER_GEN, "")
    state_key = (state_raw, pid, gen, norm_busy, norm_reason, norm_port)
    state_path = Path(state_raw)
    if not force:
        with _LAST_PROXY_STATE_LOCK:
            if _LAST_PROXY_STATE_KEY == state_key and state_path.is_file():
                return
    payload: dict[str, Any] = {
        "pid": pid,
        "gen": gen,
        "busy": norm_busy,
        "busy_reason": norm_reason,
        "console_port": norm_port,
        "updated_at": time.time(),
    }
    _atomic_write_json(state_path, payload)
    with _LAST_PROXY_STATE_LOCK:
        _LAST_PROXY_STATE_KEY = state_key


def get_backend_reload_status(
    *,
    busy: bool = False,
    busy_reason: str = "",
    watch_root: Path | None = None,
) -> dict[str, Any]:
    """Return structured backend hot-reload status for Console UI & diagnostics."""
    proxy_pid_raw = os.environ.get(ENV_PROXY_PID, "").strip()
    proxy_pid: int | None = None
    if proxy_pid_raw.isdigit():
        val = int(proxy_pid_raw)
        if val > 0:
            proxy_pid = val

    if proxy_pid is not None:
        root_env = os.environ.get(ENV_WATCH_ROOT, "").strip()
        effective_root = watch_root or (Path(root_env) if root_env else _DEFAULT_WATCH_ROOT)
        loaded_fp = _parse_fingerprint(os.environ.get(ENV_LOADED_FP, "")) or _PROCESS_START_FP
    else:
        effective_root = watch_root or _DEFAULT_WATCH_ROOT
        loaded_fp = _PROCESS_START_FP
    current_fp = compute_source_fingerprint(effective_root)
    code_stale = current_fp != loaded_fp and current_fp != (0, 0)

    reload_raw = os.environ.get(ENV_PROXY_RELOAD_FILE, "").strip()
    reload_pending = bool(reload_raw and Path(reload_raw).is_file())
    auto_reload = os.environ.get(ENV_AUTO_RELOAD, "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }

    return {
        "proxy_managed": proxy_pid is not None,
        "proxy_pid": proxy_pid,
        "worker_pid": os.getpid(),
        "code_stale": code_stale,
        "busy": bool(busy),
        "busy_reason": str(busy_reason or ""),
        "can_reload_now": bool(proxy_pid is not None and not busy),
        "auto_reload": auto_reload,
        "reload_pending": reload_pending,
    }


def request_backend_reload(
    *,
    busy: bool = False,
    busy_reason: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Signal the supervising proxy to reload the worker cleanly when idle."""
    reload_raw = os.environ.get(ENV_PROXY_RELOAD_FILE, "").strip()
    proxy_pid_raw = os.environ.get(ENV_PROXY_PID, "").strip()
    if not reload_raw or not proxy_pid_raw:
        return {
            "requested": False,
            "proxy_managed": False,
            "busy": bool(busy),
            "busy_reason": str(busy_reason or ""),
            "message": "当前后端未由薄壳代理托管，请在客户端刷新一次 MCP 以启用免重启热重载。",
        }
    if busy and not force:
        return {
            "requested": False,
            "deferred": True,
            "proxy_managed": True,
            "busy": True,
            "busy_reason": str(busy_reason or ""),
            "message": (
                f"当前存在活跃任务（{busy_reason}），为防中断已暂缓重载；"
                "待空闲后代理将自动切换新后端。"
            ),
        }
    _atomic_write_json(
        Path(reload_raw),
        {"requested_at": time.time(), "force": bool(force), "by_pid": os.getpid()},
    )
    return {
        "requested": True,
        "proxy_managed": True,
        "busy": bool(busy),
        "busy_reason": str(busy_reason or ""),
        "message": "已通知薄壳代理热重载后端，控制台将在 1~2 秒内自动重连。",
    }


class _LinePump:
    """Read lines from a child stdout pipe into a Queue without blocking stop/timeouts."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self.queue: queue.Queue[bytes | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            while True:
                line = self._stream.readline()
                if not line:
                    break
                self.queue.put(line)
        except Exception:
            pass
        finally:
            self.queue.put(None)

    def join(self, timeout: float = 1.0) -> None:
        self._thread.join(timeout=timeout)


def _parse_json_line(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _encode_json_line(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _iter_msgs(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


class StdioMcpProxy:
    """Thin stdio JSON-RPC proxy supervising a reloadable MCP worker subprocess."""

    def __init__(
        self,
        worker_cmd: list[str],
        *,
        watch_root: Path | None = None,
        state_dir: Path | None = None,
        debounce_sec: float = 0.8,
        poll_interval_sec: float = 1.5,
        handshake_timeout_sec: float = 20.0,
        auto_reload: bool | None = None,
        stdin_stream: BinaryIO | None = None,
        stdout_stream: BinaryIO | None = None,
        stderr_stream: BinaryIO | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.worker_cmd = list(worker_cmd)
        self.watch_root = (watch_root or _DEFAULT_WATCH_ROOT).resolve()
        self.state_dir = (state_dir or default_proxy_runtime_dir()).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.debounce_sec = max(0.05, float(debounce_sec))
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._fp_scan_interval_sec = (
            max(self.poll_interval_sec, 4.0)
            if self.poll_interval_sec >= 1.0
            else self.poll_interval_sec
        )
        self.handshake_timeout_sec = max(1.0, float(handshake_timeout_sec))
        if auto_reload is None:
            env_auto = os.environ.get(ENV_AUTO_RELOAD, "1").strip().lower()
            self.auto_reload = env_auto not in {"0", "false", "no", "off"}
        else:
            self.auto_reload = bool(auto_reload)

        self._stdin = stdin_stream if stdin_stream is not None else sys.stdin.buffer
        self._stdout = stdout_stream if stdout_stream is not None else sys.stdout.buffer
        self._stderr = stderr_stream if stderr_stream is not None else sys.stderr.buffer
        self._extra_env = dict(extra_env or {})

        tag = f"{os.getpid()}_{id(self) & 0xFFFF:04x}"
        self.state_file = self.state_dir / f"proxy_state_{tag}.json"
        self.reload_file = self.state_dir / f"proxy_reload_{tag}.flag"

        self._state_lock = threading.Lock()
        self._swap_lock = threading.Lock()
        self._stdout_lock = threading.Lock()
        self._stop_event = threading.Event()

        self._worker: subprocess.Popen[bytes] | None = None
        self._pump: _LinePump | None = None
        self._forward_thread: threading.Thread | None = None
        self._generation = 0
        self._worker_gen = 0

        self._loaded_fp: tuple[int, int] = compute_source_fingerprint(self.watch_root)
        self._pending_fp: tuple[int, int] | None = None
        self._pending_fp_since: float = 0.0
        self._last_fp_scan: float = 0.0

        self._saved_init_req: dict[str, Any] | None = None
        self._saved_initialized_line: bytes | None = None
        self._handshake_done = False

        self._in_flight_client_ids: set[Any] = set()
        self._in_flight_server_ids: set[Any] = set()

    def _log_err(self, message: str) -> None:
        try:
            self._stderr.write(f"[otter-vivado-proxy] {message}\n".encode("utf-8"))
            self._stderr.flush()
        except Exception:
            pass

    def _write_host(self, raw_line: bytes) -> None:
        with self._stdout_lock:
            try:
                self._stdout.write(raw_line)
                self._stdout.flush()
            except OSError:
                self._stop_event.set()

    def _read_worker_state(self) -> dict[str, Any]:
        if not self.state_file.is_file():
            return {}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _read_reload_flag(self) -> dict[str, Any] | None:
        if not self.reload_file.is_file():
            return None
        try:
            text = self.reload_file.read_text(encoding="utf-8").strip()
            if not text:
                return {"force": False}
            data = json.loads(text)
            return data if isinstance(data, dict) else {"force": False}
        except Exception:
            return {"force": False}

    def _clear_reload_flag(self) -> None:
        try:
            self.reload_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _is_idle_for_swap(self) -> bool:
        with self._state_lock:
            return not self._in_flight_client_ids and not self._in_flight_server_ids

    def _is_worker_busy(self) -> tuple[bool, str]:
        state = self._read_worker_state()
        if not state:
            return (False, "")
        # Match by worker generation token (not proc.pid!) because on Windows
        # `.venv\Scripts\python.exe` is a shim launcher whose PID differs from the
        # child python.exe's os.getpid().
        state_gen = str(state.get("gen") or "")
        if state_gen and self._worker_gen > 0 and state_gen != str(self._worker_gen):
            return (False, "")
        return (bool(state.get("busy", False)), str(state.get("busy_reason") or ""))

    def _build_worker_env(
        self,
        fp: tuple[int, int],
        *,
        worker_gen: int,
        restore_console_port: int | None = None,
    ) -> dict[str, str]:
        env = dict(os.environ)
        env.update(self._extra_env)
        env[ENV_PROXY_PID] = str(os.getpid())
        env[ENV_PROXY_STATE_FILE] = str(self.state_file)
        env[ENV_PROXY_RELOAD_FILE] = str(self.reload_file)
        env[ENV_WATCH_ROOT] = str(self.watch_root)
        env[ENV_LOADED_FP] = format_fingerprint(fp)
        env[ENV_WORKER_GEN] = str(worker_gen)
        env[ENV_AUTO_RELOAD] = "1" if self.auto_reload else "0"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        if restore_console_port and restore_console_port > 0:
            env[ENV_RESTORE_CONSOLE_PORT] = str(restore_console_port)
        else:
            env.pop(ENV_RESTORE_CONSOLE_PORT, None)
        return env

    def _spawn_process(
        self,
        fp: tuple[int, int],
        *,
        restore_console_port: int | None = None,
    ) -> tuple[subprocess.Popen[bytes], _LinePump]:
        self._worker_gen += 1
        try:
            self.state_file.unlink(missing_ok=True)
        except OSError:
            pass
        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": None,
            "env": self._build_worker_env(
                fp,
                worker_gen=self._worker_gen,
                restore_console_port=restore_console_port,
            ),
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(self.worker_cmd, **kwargs)
        assert proc.stdout is not None and proc.stdin is not None
        return proc, _LinePump(proc.stdout)

    def _stop_current_worker(self) -> int | None:
        """Gracefully close the current worker and return its console port if any."""
        state = self._read_worker_state()
        console_port = state.get("console_port")
        if type(console_port) is not int or console_port <= 0:
            console_port = None

        proc = self._worker
        pump = self._pump
        fwd = self._forward_thread
        self._worker = None
        self._pump = None
        self._forward_thread = None

        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                if sys.platform == "win32":
                    try:
                        subprocess.run(
                            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5.0,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except Exception:
                        pass
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        if pump is not None:
            pump.join(timeout=1.0)
        if fwd is not None and fwd is not threading.current_thread():
            fwd.join(timeout=1.0)
        return console_port

    def _start_forward_thread(self, proc: subprocess.Popen[bytes], pump: _LinePump) -> None:
        t = threading.Thread(
            target=self._worker_stdout_loop,
            args=(proc, pump),
            daemon=True,
        )
        self._forward_thread = t
        t.start()

    def _worker_stdout_loop(self, proc: subprocess.Popen[bytes], pump: _LinePump) -> None:
        while True:
            line = pump.queue.get()
            if line is None:
                break
            parsed = _parse_json_line(line)
            if parsed is not None:
                with self._state_lock:
                    for msg in _iter_msgs(parsed):
                        has_id = "id" in msg and msg["id"] is not None
                        has_method = "method" in msg
                        has_res = "result" in msg or "error" in msg
                        if has_id and has_res and not has_method:
                            self._in_flight_client_ids.discard(msg["id"])
                        elif has_id and has_method:
                            self._in_flight_server_ids.add(msg["id"])
            self._write_host(line)

        # If this active worker died unexpectedly while client requests were in flight,
        # fail those pending requests cleanly so the host never hangs.
        with self._state_lock:
            is_current = self._worker is proc
            orphan_ids = list(self._in_flight_client_ids) if is_current else []
            if is_current:
                self._in_flight_client_ids.clear()
                self._in_flight_server_ids.clear()
        if orphan_ids and not self._stop_event.is_set():
            for req_id in orphan_ids:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32000,
                        "message": "MCP worker exited unexpectedly before responding.",
                    },
                }
                self._write_host(_encode_json_line(err_resp))

    def _replay_handshake(self, proc: subprocess.Popen[bytes], pump: _LinePump) -> bool:
        with self._state_lock:
            init_req = dict(self._saved_init_req) if self._saved_init_req else None
            initialized_line = self._saved_initialized_line
        if init_req is None:
            return True

        self._generation += 1
        reinit_id = f"__otter_proxy_reinit_{self._generation}__"
        init_req["id"] = reinit_id
        assert proc.stdin is not None
        try:
            proc.stdin.write(_encode_json_line(init_req))
            proc.stdin.flush()
        except OSError as exc:
            self._log_err(f"handshake replay write failed: {exc}")
            return False

        deadline = time.monotonic() + self.handshake_timeout_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._log_err("handshake replay timed out waiting for worker initialize response")
                return False
            try:
                line = pump.queue.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                if proc.poll() is not None:
                    self._log_err(f"worker exited during handshake (rc={proc.returncode})")
                    return False
                continue
            if line is None:
                self._log_err("worker closed stdout during handshake replay")
                return False
            parsed = _parse_json_line(line)
            if isinstance(parsed, dict) and parsed.get("id") == reinit_id:
                if "error" in parsed:
                    self._log_err(f"worker initialize error: {parsed['error']}")
                    return False
                break

        notif = initialized_line or _encode_json_line(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        try:
            proc.stdin.write(notif)
            proc.stdin.flush()
        except OSError as exc:
            self._log_err(f"initialized notification replay failed: {exc}")
            return False
        return True

    def _emit_list_changed_notifications(self) -> None:
        with self._state_lock:
            ready = self._handshake_done
        if not ready:
            return
        for method in (
            "notifications/tools/list_changed",
            "notifications/resources/list_changed",
        ):
            self._write_host(_encode_json_line({"jsonrpc": "2.0", "method": method}))

    def _swap_worker_locked(self, *, reason: str, force: bool = False) -> bool:
        """Caller MUST hold ``self._swap_lock``."""
        if self._stop_event.is_set():
            return False
        if not self._is_idle_for_swap():
            return False
        busy, busy_reason = self._is_worker_busy()
        if busy and not force:
            return False

        self._clear_reload_flag()
        console_port = self._stop_current_worker()
        new_fp = compute_source_fingerprint(self.watch_root)
        self._loaded_fp = new_fp
        self._pending_fp = None
        self._pending_fp_since = 0.0

        try:
            proc, pump = self._spawn_process(new_fp, restore_console_port=console_port)
        except OSError as exc:
            self._log_err(f"failed to spawn worker ({reason}): {exc}")
            return False

        if not self._replay_handshake(proc, pump):
            self._worker = proc
            self._pump = pump
            self._stop_current_worker()
            return False

        self._worker = proc
        self._pump = pump
        self._start_forward_thread(proc, pump)
        self._emit_list_changed_notifications()
        self._log_err(f"reloaded worker pid={proc.pid} ({reason})")
        return True

    def _check_source_change(self, *, now: float, immediate: bool = False) -> bool:
        if not self.auto_reload:
            return False
        if not immediate and (now - self._last_fp_scan) < self._fp_scan_interval_sec:
            return False
        self._last_fp_scan = now
        cur = compute_source_fingerprint(self.watch_root)
        if cur == (0, 0) or cur == self._loaded_fp:
            self._pending_fp = None
            self._pending_fp_since = 0.0
            return False
        if self._pending_fp != cur:
            self._pending_fp = cur
            self._pending_fp_since = now
            return False
        return immediate or (now - self._pending_fp_since) >= self.debounce_sec

    def _maybe_reload_before_request(self) -> None:
        with self._state_lock:
            ready = self._handshake_done
        if not ready or not self._is_idle_for_swap():
            return
        flag = self._read_reload_flag()
        now = time.monotonic()
        source_ready = self._check_source_change(now=now, immediate=False)
        if flag is None and not source_ready:
            return
        with self._swap_lock:
            if not self._is_idle_for_swap():
                return
            flag = self._read_reload_flag()
            force = bool(flag.get("force", False)) if flag else False
            reason = "manual_reload" if flag is not None else "source_changed"
            self._swap_worker_locked(reason=reason, force=force)

    def _watcher_loop(self) -> None:
        while not self._stop_event.wait(self.poll_interval_sec):
            with self._state_lock:
                ready = self._handshake_done
            if not ready or not self._is_idle_for_swap():
                continue
            flag = self._read_reload_flag()
            now = time.monotonic()
            source_ready = self._check_source_change(now=now, immediate=False)
            if flag is None and not source_ready:
                continue
            with self._swap_lock:
                if not self._is_idle_for_swap():
                    continue
                flag = self._read_reload_flag()
                if flag is not None:
                    self._swap_worker_locked(
                        reason="console_reload", force=bool(flag.get("force", False))
                    )
                elif self._pending_fp is not None and self._pending_fp != self._loaded_fp:
                    self._swap_worker_locked(reason="idle_source_changed", force=False)

    def _ensure_worker_alive_locked(self) -> bool:
        if self._worker is not None and self._worker.poll() is None:
            return True
        return self._swap_worker_locked(reason="respawn", force=True)

    def _handle_host_line(self, raw_line: bytes) -> None:
        if not raw_line.strip():
            return
        parsed = _parse_json_line(raw_line)
        msgs = _iter_msgs(parsed) if parsed is not None else []

        is_handshake_msg = False
        for msg in msgs:
            method = msg.get("method")
            if method == "initialize" and "id" in msg:
                is_handshake_msg = True
                with self._state_lock:
                    self._saved_init_req = dict(msg)
            elif method == "notifications/initialized":
                is_handshake_msg = True
                with self._state_lock:
                    self._saved_initialized_line = raw_line
                    self._handshake_done = True

        if not is_handshake_msg:
            self._maybe_reload_before_request()

        with self._swap_lock:
            if not self._ensure_worker_alive_locked():
                for msg in msgs:
                    if "id" in msg and msg["id"] is not None and "method" in msg:
                        self._write_host(
                            _encode_json_line(
                                {
                                    "jsonrpc": "2.0",
                                    "id": msg["id"],
                                    "error": {
                                        "code": -32000,
                                        "message": "MCP worker failed to start; see stderr.",
                                    },
                                }
                            )
                        )
                return

            with self._state_lock:
                for msg in msgs:
                    has_id = "id" in msg and msg["id"] is not None
                    has_method = "method" in msg
                    has_res = "result" in msg or "error" in msg
                    if has_id and has_method:
                        self._in_flight_client_ids.add(msg["id"])
                    elif has_id and has_res and not has_method:
                        self._in_flight_server_ids.discard(msg["id"])

            assert self._worker is not None and self._worker.stdin is not None
            try:
                self._worker.stdin.write(raw_line)
                self._worker.stdin.flush()
            except OSError as exc:
                self._log_err(f"write to worker stdin failed: {exc}")
                with self._state_lock:
                    for msg in msgs:
                        if "id" in msg and msg["id"] is not None and "method" in msg:
                            self._in_flight_client_ids.discard(msg["id"])
                            self._write_host(
                                _encode_json_line(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": msg["id"],
                                        "error": {
                                            "code": -32000,
                                            "message": f"MCP worker pipe broken: {exc}",
                                        },
                                    }
                                )
                            )

    def run(self) -> int:
        """Start initial worker, pump stdio until host EOF, and clean up reliably."""
        with self._swap_lock:
            self._loaded_fp = compute_source_fingerprint(self.watch_root)
            proc, pump = self._spawn_process(self._loaded_fp)
            self._worker = proc
            self._pump = pump
            self._start_forward_thread(proc, pump)

        watcher = threading.Thread(target=self._watcher_loop, daemon=True)
        watcher.start()

        try:
            while not self._stop_event.is_set():
                line = self._stdin.readline()
                if not line:
                    break
                self._handle_host_line(line)
        except KeyboardInterrupt:
            pass
        finally:
            self._stop_event.set()
            with self._swap_lock:
                self._stop_current_worker()
            for tmp in (self.state_file, self.reload_file):
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        return 0


def run_vivado_mcp_proxy() -> int:
    """Entry point for ``python -m vivado_mcp`` (thin stdio proxy shell)."""
    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, signal.default_int_handler)
            except Exception:
                pass
    cmd = [sys.executable, "-B", "-m", "vivado_mcp", "serve", "--worker"]
    proxy = StdioMcpProxy(cmd, watch_root=_DEFAULT_WATCH_ROOT)
    return proxy.run()

"""多工程 / 多线程 Vivado 并发准入、单工程原子写锁与子进程归并测试（全模拟，不启动 Vivado）。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import Context

from vivado_mcp import batch_jobs, concurrency, system_telemetry
from vivado_mcp.server import AppContext, mcp
from vivado_mcp.tools import batch_tools, console_app_tools
from vivado_mcp.vivado.session_manager import SessionManager


class _FakeStream:
    def __init__(self, lines: list[bytes] | None = None) -> None:
        self._lines = list(lines or [])

    async def readline(self) -> bytes:
        if not self._lines:
            return b""
        return self._lines.pop(0)


class _FakeProc:
    def __init__(self, pid: int = 54321, delay: float = 0.05) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self._delay = delay
        self._done = asyncio.Event()
        self.stdout = _FakeStream([b"INFO: [Vivado 12-1] done\n"])
        self.stderr = _FakeStream([])

    async def wait(self) -> int:
        try:
            await asyncio.wait_for(self._done.wait(), timeout=self._delay)
        except asyncio.TimeoutError:
            pass
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15
        self._done.set()

    def kill(self) -> None:
        self.returncode = -9
        self._done.set()


def _make_ctx(tmp_path: Path) -> tuple[Context, AppContext]:
    jobs_dir = tmp_path / "jobs"
    manager = SessionManager(vivado_path="C:/Xilinx/Vivado/2024.2/bin/vivado.bat")
    app_ctx = AppContext(
        session_manager=manager,
        batch_jobs=batch_jobs.BatchJobRegistry(jobs_dir=jobs_dir),
    )
    req = SimpleNamespace(lifespan_context=app_ctx)
    ctx = Context(request_context=req, mcp_server=mcp)
    return ctx, app_ctx


async def _call_json(name: str, args: dict, ctx: Context) -> dict:
    res = await mcp.call_tool(name, args, context=ctx)
    assert not res.is_error
    return json.loads(res.content[0].text)


def test_extract_tcl_project_access_modes_and_var_resolution(tmp_path):
    # 1. Parameterized project write Tcl (reproducing real Huatai 7ev_io script)
    tcl_write = """
# Build XCZU7EV in separate worktree
set root "E:/Huatai/23_KY_26_OE02_17_7ev_io"
set proj_dir [file join $root 04_Project PRJ_GMAX3405_XCZU7EV]
set xpr [file join $proj_dir PRJ_GMAX3405_XCZU7EV.xpr]
open_project $xpr
launch_runs impl_1 -to_step write_bitstream -jobs 4
wait_on_run impl_1
"""
    acc_w = concurrency.extract_tcl_project_access(tcl_write)
    assert acc_w["access_mode"] == "project_write"
    assert acc_w["project_name"] == "PRJ_GMAX3405_XCZU7EV"
    assert acc_w["project_root"].replace("\\", "/").endswith(
        "23_KY_26_OE02_17_7ev_io/04_Project/PRJ_GMAX3405_XCZU7EV"
    )

    # 2. Read-only checkpoint report_power (reproducing 65335855 Incident 2)
    dcp_path = (
        "E:/Huatai/23_KY_26_OE02_17/04_Project/PRJ_GMAX3405_XC7K325/"
        "PRJ_GMAX3405_XC7K325.runs/impl_1/XC7K325_TOP_routed.dcp"
    )
    tcl_dcp = f"""
set dcp "{dcp_path}"
open_checkpoint $dcp
report_power -file power_routed.rpt
"""
    acc_dcp = concurrency.extract_tcl_project_access(tcl_dcp)
    assert acc_dcp["access_mode"] == "checkpoint_read"
    assert acc_dcp["dcp_path"].replace("\\", "/").endswith("XC7K325_TOP_routed.dcp")

    # 3. Read-only project inspection
    ro_xpr = "E:/Huatai/23_KY_26_OE02_17/04_Project/PRJ_GMAX3405_XC7K325/PRJ_GMAX3405_XC7K325.xpr"
    tcl_ro = f"""
open_project -read_only "{ro_xpr}"
report_timing_summary -file timing.rpt
"""
    acc_ro = concurrency.extract_tcl_project_access(tcl_ro)
    assert acc_ro["access_mode"] == "project_read"
    assert acc_ro["project_name"] == "PRJ_GMAX3405_XC7K325"

    # 4. Isolated OOC synth (reproducing 65335855 Incident 1)
    tcl_ooc = """
read_verilog -sv top.sv
synth_design -top foo_top -part xc7k325tffg900-2 -mode out_of_context
"""
    acc_ooc = concurrency.extract_tcl_project_access(tcl_ooc, kind="ooc_synth")
    assert acc_ooc["access_mode"] == "ooc_isolated"


def test_atomic_project_lock_blocks_same_project_allows_other_worktree_and_evicts_dead_pid(
    tmp_path, monkeypatch
):
    jobs_dir = tmp_path / "jobs"
    proj_7ev = tmp_path / "wt_7ev_io" / "04_Project" / "PRJ_GMAX3405_XCZU7EV"
    proj_7k = tmp_path / "wt_main" / "04_Project" / "PRJ_GMAX3405_XC7K325"
    proj_7ev.mkdir(parents=True)
    proj_7k.mkdir(parents=True)

    cur_pid = os.getpid()
    # 1. Acquire lock on proj_7ev
    ok1, holder1 = concurrency.try_acquire_project_lock(
        proj_7ev,
        job_id="job_7ev_1",
        client="Antigravity",
        pid=cur_pid,
        owner_pid=cur_pid,
        jobs_dir=jobs_dir,
    )
    assert ok1 is True
    assert holder1 is not None and holder1["job_id"] == "job_7ev_1"

    # 2. Same project (with different casing / slashes) MUST be blocked
    ok2, holder2 = concurrency.try_acquire_project_lock(
        str(proj_7ev).upper().replace("\\", "/"),
        job_id="job_7ev_2",
        client="Codex",
        pid=cur_pid,
        owner_pid=cur_pid,
        jobs_dir=jobs_dir,
    )
    assert ok2 is False
    assert holder2 is not None
    assert holder2["job_id"] == "job_7ev_1"
    assert holder2["client"] == "Antigravity"

    # 3. Different worktree / project MUST succeed simultaneously
    ok3, holder3 = concurrency.try_acquire_project_lock(
        proj_7k,
        job_id="job_7k_1",
        client="Codex",
        pid=cur_pid,
        owner_pid=cur_pid,
        jobs_dir=jobs_dir,
    )
    assert ok3 is True
    assert holder3 is not None and holder3["job_id"] == "job_7k_1"

    active = concurrency.list_active_project_locks(jobs_dir)
    assert {a["job_id"] for a in active} == {"job_7ev_1", "job_7k_1"}

    # 4. Wrong job_id cannot release someone else's lock
    concurrency.release_project_lock(proj_7ev, job_id="wrong_id", jobs_dir=jobs_dir)
    assert len(concurrency.list_active_project_locks(jobs_dir)) == 2

    # 5. Correct job_id releases cleanly
    concurrency.release_project_lock(proj_7ev, job_id="job_7ev_1", jobs_dir=jobs_dir)
    assert [a["job_id"] for a in concurrency.list_active_project_locks(jobs_dir)] == ["job_7k_1"]

    # 6. Stale dead-PID lock is automatically evicted on next acquire
    monkeypatch.setattr(concurrency, "is_pid_alive", lambda pid: pid == cur_pid)
    ok_dead, _ = concurrency.try_acquire_project_lock(
        proj_7ev,
        job_id="stale_dead_job",
        client="OldClient",
        pid=999999,
        owner_pid=999999,
        jobs_dir=jobs_dir,
    )
    assert ok_dead is True
    ok_takeover, holder_takeover = concurrency.try_acquire_project_lock(
        proj_7ev,
        job_id="fresh_job",
        client="Antigravity",
        pid=cur_pid,
        owner_pid=cur_pid,
        jobs_dir=jobs_dir,
    )
    assert ok_takeover is True
    assert holder_takeover is not None and holder_takeover["job_id"] == "fresh_job"


def test_child_vivado_process_marked_non_orphan_and_collapsed_into_single_build(
    tmp_path, monkeypatch
):
    """复现 65335855 场景：父批处理 vivado.exe (PID 4176) 派生子 impl_1 vivado.exe (PID 72860)。"""
    tcl_file = tmp_path / "run_7ev.tcl"
    xpr_7ev = (
        "E:/Huatai/23_KY_26_OE02_17_7ev_io/04_Project/"
        "PRJ_GMAX3405_XCZU7EV/PRJ_GMAX3405_XCZU7EV.xpr"
    )
    tcl_file.write_text(
        f'open_project "{xpr_7ev}"\nlaunch_runs impl_1 -jobs 4\n',
        encoding="utf-8",
    )
    log_file = tmp_path / "vivado.log"
    log_file.write_text("INFO: running impl_1\n", encoding="utf-8")

    # Windows launch_runs chain: parent vivado (4176) -> cmd.exe (68416) -> child vivado (72860)
    parent_map = {4176: 1000, 68416: 4176, 72860: 68416}
    raw_procs = [
        {
            "pid": 4176,
            "parent_pid": 1000,
            "name": "vivado.exe",
            "rss_mb": 420.0,
            "uptime_sec": 600.0,
            "command_hint": f'vivado.exe -mode batch -source "{tcl_file}" -log "{log_file}"',
            "inferred_client": "Antigravity",
            "inferred_client_pid": 1000,
            "killable": True,
        },
        {
            "pid": 72860,
            "parent_pid": 68416,
            "name": "vivado.exe",
            "rss_mb": 3400.0,
            "uptime_sec": 450.0,
            "command_hint": (
                "vivado.exe -log XCZU7EV_TOP.vdi -applog -m64 -product Vivado "
                "-mode batch -source XCZU7EV_TOP.tcl"
            ),
            "inferred_client": "Antigravity",
            "inferred_client_pid": 1000,
            "killable": True,
        },
    ]
    monkeypatch.setattr(
        system_telemetry, "_raw_eda_process_list", lambda: (parent_map, raw_procs)
    )

    scanned = system_telemetry.scan_eda_processes({})
    by_pid = {p["pid"]: p for p in scanned}
    assert by_pid[4176]["is_child_vivado"] is False
    assert by_pid[4176]["is_orphan"] is False
    assert by_pid[72860]["is_child_vivado"] is True
    assert by_pid[72860]["is_orphan"] is False

    # Console external job synthesizer must NOT create a duplicate job card for child PID 72860
    synth_jobs, _ = console_app_tools._synthesize_external_vivado_jobs(
        {"eda_processes": scanned}, []
    )
    assert [j["pid"] for j in synth_jobs] == [4176]

    # Concurrency inventory must collapse parent + child into 1 logical active build
    active = concurrency.collect_active_vivado_builds(
        telemetry={"eda_processes": scanned},
        jobs_dir=tmp_path / "empty_jobs",
    )
    assert len(active) == 1
    assert active[0]["pid"] == 4176
    assert active[0]["proj"] == "PRJ_GMAX3405_XCZU7EV"


def test_evaluate_vivado_admission_reproduces_both_65335855_scenarios():
    # Scenario A (Incident 1): external BD script running on PRJ_DEBUG_XC7K325, 23.9 GB free
    # Incoming isolated OOC synth MUST be allowed immediately!
    active_bd = [
        {
            "proj": "PRJ_DEBUG_XC7K325",
            "project_root": "E:/Huatai/PRJ_DEBUG_XC7K325",
            "path_short": "Huatai/PRJ_DEBUG_XC7K325",
            "mode": "project_write",
            "client": "外部",
            "pid": 12345,
            "job_id": "",
        }
    ]
    v_ooc = concurrency.evaluate_vivado_admission(
        active_builds=active_bd,
        ram_avail_gb=23.9,
        commit_avail_gb=20.0,
        cpu_count=16,
        access_mode="ooc_isolated",
    )
    assert v_ooc["verdict"] == "safe_parallel"
    assert v_ooc["can_start"] is True
    assert v_ooc["recommended_jobs"] >= 2

    # Scenario B (Incident 2): 7ev_io running impl_1, main wants read-only report_power
    active_7ev = [
        {
            "proj": "PRJ_GMAX3405_XCZU7EV",
            "project_root": "E:/Huatai/23_KY_26_OE02_17_7ev_io/04_Project/PRJ_GMAX3405_XCZU7EV",
            "path_short": "23_KY_26_OE02_17_7ev_io/04_Project/PRJ_GMAX3405_XCZU7EV",
            "mode": "project_write",
            "client": "Antigravity",
            "pid": 4176,
            "job_id": "20261208_235132_tcl_1d4310",
            "watch_cmd": "python -B -m vivado_mcp watch --job 20261208_235132_tcl_1d4310",
        }
    ]
    v_power = concurrency.evaluate_vivado_admission(
        active_builds=active_7ev,
        ram_avail_gb=25.0,
        commit_avail_gb=22.0,
        cpu_count=16,
        target_project_root="E:/Huatai/23_KY_26_OE02_17/04_Project/PRJ_GMAX3405_XC7K325",
        access_mode="checkpoint_read",
    )
    assert v_power["verdict"] == "safe_parallel"
    assert v_power["can_start"] is True
    assert v_power["recommended_jobs"] == 1

    # Scenario C: different worktree project_write MUST be allowed with bounded -jobs
    v_other_write = concurrency.evaluate_vivado_admission(
        active_builds=active_7ev,
        ram_avail_gb=25.0,
        commit_avail_gb=22.0,
        cpu_count=16,
        target_project_root="E:/Huatai/23_KY_26_OE02_17/04_Project/PRJ_GMAX3405_XC7K325",
        access_mode="project_write",
    )
    assert v_other_write["verdict"] == "safe_parallel"
    assert v_other_write["can_start"] is True
    assert v_other_write["recommended_jobs"] == 4

    # Scenario D: SAME normalized project_write MUST hard-block
    v_same = concurrency.evaluate_vivado_admission(
        active_builds=active_7ev,
        ram_avail_gb=25.0,
        commit_avail_gb=22.0,
        cpu_count=16,
        target_project_root=r"e:\huatai\23_ky_26_oe02_17_7ev_io\04_project\PRJ_GMAX3405_XCZU7EV",
        access_mode="project_write",
    )
    assert v_same["verdict"] == "conflict_same_project"
    assert v_same["can_start"] is False
    assert v_same["blocker"]["job_id"] == "20261208_235132_tcl_1d4310"

    # Scenario E: Tight memory / Windows commit while another Vivado is running MUST pause
    v_tight = concurrency.evaluate_vivado_admission(
        active_builds=active_7ev,
        ram_avail_gb=4.2,
        commit_avail_gb=4.0,
        cpu_count=16,
        orphan_count=2,
        target_project_root="E:/Huatai/23_KY_26_OE02_17/04_Project/PRJ_GMAX3405_XC7K325",
        access_mode="project_write",
    )
    assert v_tight["verdict"] == "wait_memory_tight"
    assert v_tight["can_start"] is False
    assert "残留进程" in v_tight["reason"]

    # Scenario F: Idle machine
    v_idle = concurrency.evaluate_vivado_admission(
        active_builds=[],
        ram_avail_gb=30.0,
        commit_avail_gb=28.0,
        cpu_count=16,
    )
    assert v_idle["verdict"] == "idle_clear"
    assert v_idle["can_start"] is True
    assert v_idle["recommended_jobs"] == 8


@pytest.mark.asyncio
async def test_run_batch_tcl_admission_gate_and_get_build_summary_budget(tmp_path, monkeypatch):
    ctx, app_ctx = _make_ctx(tmp_path)
    proj_a = tmp_path / "wt_a" / "PRJ_A"
    proj_b = tmp_path / "wt_b" / "PRJ_B"
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    xpr_a = proj_a / "PRJ_A.xpr"
    xpr_b = proj_b / "PRJ_B.xpr"
    xpr_a.write_text("<Project/>", encoding="utf-8")
    xpr_b.write_text("<Project/>", encoding="utf-8")

    cur_pid = os.getpid()
    # Pretend Thread 1 already holds an active project lock on PRJ_A
    ok, _ = concurrency.try_acquire_project_lock(
        proj_a,
        job_id="20261208_235132_tcl_holder",
        client="Antigravity",
        xpr_path=str(xpr_a),
        goal="实现 PRJ_A",
        pid=cur_pid,
        owner_pid=cur_pid,
        jobs_dir=app_ctx.batch_jobs.jobs_dir,
    )
    assert ok is True

    fake_telemetry = {
        "ram_used_gb": 28.5,
        "ram_total_gb": 61.6,
        "ram_avail_gb": 33.1,
        "ram_pct": 46.3,
        "cpu_count": 16,
        "vivado_count": 1,
        "eda_count": 1,
        "orphan_count": 0,
        "eda_processes": [],
    }
    fake_commit = {"commit_avail_gb": 24.0, "commit_total_gb": 70.0, "commit_pct": 65.7}
    monkeypatch.setattr(
        batch_tools, "collect_system_telemetry", lambda *a, **kw: dict(fake_telemetry)
    )
    monkeypatch.setattr(batch_tools, "get_host_commit_memory", lambda: dict(fake_commit))
    monkeypatch.setattr(
        batch_jobs, "find_vivado", lambda explicit=None: "C:/Xilinx/Vivado/2024.2/bin/vivado.bat"
    )

    spawned_count = 0

    async def _fake_exec(*args, **kwargs):
        nonlocal spawned_count
        spawned_count += 1
        return _FakeProc(pid=cur_pid, delay=0.02)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    # 1. Attempting to write SAME project PRJ_A MUST be blocked before spawning Vivado
    blocked = await _call_json(
        "run_batch_tcl",
        {
            "tcl_content": f'open_project "{xpr_a.as_posix()}"\nlaunch_runs synth_1 -jobs 4\n',
            "wait": False,
        },
        ctx,
    )
    assert blocked["verdict"] == "conflict_same_project"
    assert blocked["can_start"] is False
    assert blocked["blocker"]["job_id"] == "20261208_235132_tcl_holder"
    assert "watch --job 20261208_235132_tcl_holder" in blocked["watch_cmd"]
    assert spawned_count == 0

    # 2. Writing DIFFERENT project PRJ_B MUST be allowed in parallel immediately
    allowed = await _call_json(
        "run_batch_tcl",
        {
            "tcl_content": f'open_project "{xpr_b.as_posix()}"\nlaunch_runs synth_1 -jobs 4\n',
            "wait": True,
            "timeout_seconds": 10,
        },
        ctx,
    )
    assert "error" not in allowed
    assert spawned_count == 1
    assert allowed["parallel_info"]["verdict"] == "safe_parallel"
    assert allowed["parallel_info"]["rec_jobs"] == 4

    # 3. get_build_summary() MUST stay < 1024 B and expose concurrency + active_projects
    res = await mcp.call_tool("get_build_summary", {}, context=ctx)
    assert not res.is_error
    raw_text = res.content[0].text
    assert len(raw_text.encode("utf-8")) < 1024
    overview = json.loads(raw_text)
    assert overview["ram"]["commit_avail_gb"] == 24.0
    assert overview["concurrency"]["verdict"] == "parallel_ok_other_projects"
    assert overview["concurrency"]["other_proj_ok"] is True
    assert overview["concurrency"]["same_proj_ok"] is False
    assert overview["concurrency"]["rec_jobs"] == 4
    assert any(p["proj"] == "PRJ_A" for p in overview["active_projects"])

    await app_ctx.batch_jobs.close()

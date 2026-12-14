"""入口模块：支持子命令 + MCP server 启动。

用法：
    python -m vivado_mcp              # 启动 MCP server（stdio，供 AI 工具调用）
    python -m vivado_mcp serve         # 同上，显式
    python -m vivado_mcp install       # 注入 Vivado_init.tcl
    python -m vivado_mcp uninstall     # 从 Vivado_init.tcl 移除
    python -m vivado_mcp doctor        # 只读环境诊断
    python -m vivado_mcp version       # 显示版本
    python -m vivado_mcp remote --help # 远程构建 CLI，不启动本地会话
    vivado-mcp install --port 9998     # 使用自定义端口
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from vivado_mcp import __version__


def _should_use_proxy(*, worker: bool = False, no_proxy: bool = False) -> bool:
    if worker or no_proxy:
        return False
    direct = os.environ.get("OTTER_MCP_DIRECT", "").strip().lower()
    return direct not in {"1", "true", "yes", "on"}


def main() -> None:
    # Fast-path for default stdio MCP server: launch lightweight thin proxy
    # BEFORE importing heavy CLI/MCP sub-modules so the supervising shell stays tiny.
    if (len(sys.argv) == 1 or sys.argv[1:] == ["serve"]) and _should_use_proxy():
        from vivado_mcp.mcp_proxy import run_vivado_mcp_proxy

        sys.exit(run_vivado_mcp_proxy())

    if len(sys.argv) > 1 and sys.argv[1] == "remote":
        from vivado_mcp.remote_build.core import main as remote_main

        sys.exit(remote_main(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "watch":
        from vivado_mcp.watch_cli import watch_main

        sys.exit(watch_main(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "run-batch":
        from vivado_mcp.run_batch_cli import run_batch_main

        sys.exit(run_batch_main(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "preflight":
        from vivado_mcp.preflight import preflight_main

        sys.exit(preflight_main(sys.argv[2:]))

    if len(sys.argv) > 1 and sys.argv[1] == "desktop-window":
        from vivado_mcp.desktop_window import desktop_window_main

        sys.exit(desktop_window_main(sys.argv[2:]))

    parser = argparse.ArgumentParser(
        prog="vivado-mcp",
        description="Vivado MCP Server — AI 驱动的 FPGA 开发助手。",
    )
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--no-proxy",
        action="store_true",
        help="直连启动 MCP server，不启用热重载薄壳代理。",
    )
    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND")
    sub.add_parser("remote", help="远程构建、排队、交付和离线报告；见 remote --help。")
    p_plugin = sub.add_parser("plugin", help="生成绑定唯一源码的宿主原生插件壳，不安装宿主。")
    p_plugin.add_argument("--client", choices=("codex", "antigravity", "workbuddy", "cursor"), required=True)
    p_plugin.add_argument("--output", type=Path, required=True, help="新的绝对插件目录。")

    # serve (默认)
    p_serve = sub.add_parser(
        "serve",
        help="启动 MCP server（stdio 传输，默认带免重启热重载薄壳代理）。",
    )
    p_serve.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    p_serve.add_argument(
        "--no-proxy",
        action="store_true",
        help="直连启动 MCP server，不启用热重载薄壳代理。",
    )

    # install
    p_install = sub.add_parser(
        "install",
        help="注入 Vivado_init.tcl，让 Vivado GUI 启动时自动开启 TCP server。",
    )
    p_install.add_argument(
        "vivado_path",
        nargs="?",
        help="Vivado 可执行文件路径（可选，留空则自动检测）。",
    )
    p_install.add_argument(
        "--port",
        type=int,
        default=9999,
        help="监听端口（默认 9999；server 只绑定该端口，被占即退出不滑动）。",
    )

    # uninstall
    p_uninstall = sub.add_parser(
        "uninstall",
        help="从 Vivado_init.tcl 移除 vivado-mcp 注入。",
    )
    p_uninstall.add_argument(
        "vivado_path",
        nargs="?",
        help="Vivado 可执行文件路径（可选）。",
    )

    # version
    sub.add_parser("version", help="显示版本号并退出。")
    p_versions = sub.add_parser("versions", help="只读列出本机 Vivado 安装与默认选择，不启动 EDA。")
    p_versions.add_argument("--json", action="store_true", help="输出安装路径和版本推断的 JSON。")

    p_profiles = sub.add_parser(
        "profiles", help="只读列出可用的命名工具链 Profile（含自动发现与 profiles.toml）。"
    )
    p_profiles.add_argument("--json", action="store_true", help="以 JSON 格式输出。")

    # doctor
    p_doctor = sub.add_parser(
        "doctor",
        help="诊断 Vivado、init Tcl、协议端口和 MCP 客户端配置。",
    )
    p_doctor.add_argument(
        "vivado_path",
        nargs="?",
        help="Vivado 可执行文件路径（可选，留空则自动检测）。",
    )
    p_doctor.add_argument("--port", type=int, default=9999, help="检查的 TCP 端口（默认 9999）。")
    p_doctor.add_argument("--json", action="store_true", help="输出稳定 JSON 结构。")
    p_doctor.add_argument(
        "--fix",
        action="store_true",
        help="仅修复安全项：复用 install，并备份后原子写入缺失的客户端配置。",
    )
    p_doctor.add_argument(
        "--client",
        choices=("all", "claude-code", "codex"),
        default="all",
        help="--fix 要配置的 MCP 客户端（默认 all）。",
    )

    p_monitor = sub.add_parser("monitor", help="只读观察已有 GUI run，或打开明确回放面板。")
    p_monitor.add_argument("--port", type=int, default=9999, help="已有 GUI 的协议端口。")
    p_monitor.add_argument("--run", default="impl_1", help="实际 run 名称。")
    p_monitor.add_argument(
        "--target", default="route_design",
        choices=("synth_design", "route_design", "write_bitstream"),
        help="要观察的完成目标，不能将中间步骤 Complete 当作该目标完成。",
    )
    p_monitor.add_argument("--replay", help="读取带 VMCP_RUN 标记的回放文本，不连接 EDA。")
    p_monitor.add_argument("--json", action="store_true", help="输出一次结构化采样并退出。")

    p_console = sub.add_parser(
        "console", help="以独立无顶栏窗口打开 Vivado 控制台，不启动 Vivado。"
    )
    p_console.add_argument(
        "--inspect", help="启动时默认检视的 .xpr、.runs 或报告目录。"
    )
    p_console.add_argument(
        "--no-browser", action="store_true", help="只输出 URL，不自动打开控制台窗口。"
    )
    p_console.add_argument(
        "--browser",
        action="store_true",
        help="改用普通浏览器标签页打开（默认以无地址栏独立应用窗口打开）。",
    )
    p_console.add_argument(
        "--port",
        type=int,
        default=None,
        help="回环 HTTP 端口（默认 18765，可通过 OTTER_VIVADO_CONSOLE_PORT 覆盖）。",
    )
    p_console.add_argument(
        "--daemon",
        action="store_true",
        help="后台独立常驻启动控制台并立即以无顶栏独立窗口打开，脱离当前终端与 AI 客户端生命周期。",
    )
    p_console.add_argument(
        "--wait-port",
        action="store_true",
        help="重启切换时等待旧实例释放端口后再绑定。",
    )
    p_debug = sub.add_parser("debug", help="人机共用 ILA/VIO 面板；连接已有 GUI 或显式演示。")
    p_debug.add_argument("--port", type=int, default=9999, help="已有 GUI 的协议端口。")
    p_debug.add_argument("--demo", action="store_true", help="合成演示，不连接 Vivado/板卡。")
    p_debug.add_argument("--panel", help="消费者工程中的 JSON 控件描述。")
    p_debug.add_argument("--target", help="精确的已打开 Hardware Manager target 名称。")
    p_debug.add_argument("--device", help="明确 target 内的完整 device 名称。")
    p_debug.add_argument("--json", action="store_true", help="输出一次调试状态并退出。")
    p_prepare = sub.add_parser("debug-prepare", help="离线生成调试工程计划，或准备已有 GUI 工程。")
    p_prepare.add_argument("--spec", required=True, help="消费者工程中的调试设计 JSON 描述。")
    p_prepare.add_argument("--port", type=int, default=9999, help="已有 GUI 的协议端口。")
    p_prepare_mode = p_prepare.add_mutually_exclusive_group()
    p_prepare_mode.add_argument("--apply", action="store_true", help="检查并准备当前 GUI 工程。")
    p_prepare_mode.add_argument("--output-dir", help="离线保存计划和模板，仅创建新文件。")
    p_artifacts = sub.add_parser("debug-artifacts", help="离线核对 bit/ltx 完整性和预期探针。")
    p_artifacts.add_argument("--bit", required=True, help="已构建的 .bit 文件路径。")
    p_artifacts.add_argument("--ltx", required=True, help="对应 .ltx 文件路径。")
    p_artifacts.add_argument("--expected", help="消费者预期器件/核/探针的 JSON；省略则仅摸底。")
    p_artifacts.add_argument("--manifest", help="导出交付包的 manifest.json，核对全包指纹。")
    p_export = sub.add_parser("debug-export", help="在专用空会话中从实现 DCP 导出调试交付包。")
    p_export.add_argument("--checkpoint", required=True, help="已完成实现的 DCP 路径。")
    p_export.add_argument(
        "--output-dir",
        help="父目录已存在的新交付目录；省略时按工程约定新建 Debug/<时间>_bundle。",
    )
    p_export.add_argument("--part", required=True, help="检查点的完整器件名称。")
    p_export.add_argument("--port", type=int, required=True, help="专用空 GUI 会话的协议端口。")
    p_export.add_argument("--source-revision", help="声明的源码提交；不作为已验证的来源。")
    p_export.add_argument("--timeout", type=int, default=1800, help="等待秒数；超时不取消 Vivado。")
    p_wave = sub.add_parser("ila-waveform", help="离线读取 VCD 为消费者波形 JSON。")
    p_wave.add_argument("--file", required=True, help="数字 VCD 文件路径。")
    p_wave.add_argument("--signal", action="append", help="精确 VCD 标识符，可重复指定。")
    p_wave.add_argument("--catalog", action="store_true", help="仅信号目录，不返回事件。")
    p_wave.add_argument("--start-tick", default="0")
    p_wave.add_argument("--end-tick")
    p_wave.add_argument("--offset", type=int, default=0)
    p_wave.add_argument("--limit", type=int, default=1000)
    p_wave.add_argument("--expected-sha256", help="分页时锁定首份文件指纹。")
    p_analysis = sub.add_parser("ila-analyze", help="按消费者声明只读分析 VCD，输出证据 JSON。")
    p_analysis.add_argument("--file", required=True, help="数字 VCD 文件。")
    p_analysis.add_argument("--spec", required=True, help="消费者分析规则 JSON。")
    p_analysis.add_argument("--start-tick", default="0")
    p_analysis.add_argument("--end-tick")
    p_analysis.add_argument("--expected-sha256")
    p_local = sub.add_parser("local-batch", help="本机同步运行 vivado -mode batch -source，返回 Vivado 退出码。")
    p_local.add_argument("--tcl", required=True, help="要执行的 Tcl 脚本。")
    p_local.add_argument("--workspace", help="Vivado 工作目录，默认当前目录。")
    p_local.add_argument("--log", help="Vivado 日志文件；不给则 -nolog。")
    p_local.add_argument("--vivado-path", help="显式 Vivado 路径；默认按插件查找顺序。")
    p_local.add_argument("tclargs", nargs=argparse.REMAINDER, help="-- 之后的参数原样作为 -tclargs。")

    from vivado_mcp.build_cli import add_arguments
    from vivado_mcp.run_batch_cli import add_run_batch_arguments
    from vivado_mcp.watch_cli import add_watch_arguments

    add_arguments(sub.add_parser("build", help="共用 Tcl 清单选择本地 batch 或远程 host。"))
    add_run_batch_arguments(
        sub.add_parser(
            "run-batch",
            help="CLI 发起已注册到控制台的 Vivado 批处理任务（文件化 stdio，支持 --detach）。",
        )
    )
    add_watch_arguments(
        sub.add_parser("watch", help="零 Token 后台只读观察 Vivado 运行/批处理任务。")
    )
    from vivado_mcp.preflight import add_preflight_arguments

    add_preflight_arguments(
        sub.add_parser("preflight", help="不启动 Vivado 的工程预检（文件/顶层/BD-IP 过期/lint）。")
    )
    p_summary = sub.add_parser(
        "report-summary", help="只读提取目录中的时序、资源和 Critical Warning。"
    )
    p_summary.add_argument("--dir", required=True, help="日志或报告目录，递归读取 log/rpt/txt。")
    p_summary.add_argument("--json", action="store_true", help="输出结构化 JSON。")

    p_init = sub.add_parser(
        "init-project",
        help="按统一规范初始化原生 Vivado 工程骨架（可选 --create-xpr 立即生成 .xpr）。",
    )
    p_init.add_argument("project_dir", help="目标工程目录路径。")
    p_init.add_argument("--part", required=True, help="目标 Vivado 器件型号。")
    p_init.add_argument("--name", default="", help="工程名（默认取目录名，须符合 UG895）。")
    p_init.add_argument("--top", default="", help="顶层模块名（默认由器件推导 <CHIP>_TOP）。")
    p_init.add_argument(
        "--lang", choices=("sv", "v"), default="sv", help="顶层 RTL 语言（默认 sv）。"
    )
    p_init.add_argument(
        "--with-vitis", action="store_true", help="同时准备干净的 Vitis/.gitignore。"
    )
    p_init.add_argument(
        "--allow-existing",
        action="store_true",
        help="允许在非空目录补齐缺失文件（不覆盖已有文件）。",
    )
    p_init.add_argument(
        "--create-xpr", action="store_true", help="立即调用 Vivado batch 生成原生 .xpr。"
    )
    p_init.add_argument("--vivado-path", default="", help="显式 Vivado 可执行文件路径。")

    p_promote = sub.add_parser(
        "promote",
        help="将 .runs/impl_1 或指定产物签出到 Download/（或单层 Download/<label>/）。",
    )
    p_promote.add_argument("project", help="工程 .xpr 路径或工程目录。")
    p_promote.add_argument(
        "--file", dest="files", action="append", help="显式产物路径；省略则收集 impl_1。"
    )
    p_promote.add_argument(
        "--label", default="", help="可选单层留档标签（落 Download/<label>/，不套 archive/）。"
    )
    p_promote.add_argument("--note", default="", help="写入 Download/README.md 的用途说明。")
    p_promote.add_argument(
        "--run", default="impl_1", help="自动收集产物时的 run 名称（默认 impl_1）。"
    )
    p_promote_ow = p_promote.add_mutually_exclusive_group()
    p_promote_ow.add_argument(
        "--overwrite", action="store_true", default=None, help="允许覆盖已有文件。"
    )
    p_promote_ow.add_argument(
        "--no-overwrite", dest="overwrite", action="store_false", help="禁止覆盖已有文件。"
    )
    p_promote.add_argument(
        "--normalize-xpr",
        action="store_true",
        help="同时将 .xpr 顶行绝对 Path 还原为相对路径。",
    )
    p_promote.add_argument(
        "--sha256-manifest",
        action="store_true",
        default=None,
        help="强制创建/更新 Download/manifest.sha256（若文件已存在则默认自动更新）。",
    )

    p_norm = sub.add_parser(
        "normalize-xpr",
        help="检查或还原 .xpr 顶行被 Vivado 改写的绝对 Path 为相对文件名。",
    )
    p_norm.add_argument("xpr", nargs="?", help="目标 .xpr 文件路径（也可用 --xpr）。")
    p_norm.add_argument("--xpr", dest="xpr_opt", metavar="XPR", help="同位置参数 xpr。")
    p_norm.add_argument(
        "--check", "--check-only", dest="check", action="store_true",
        help="仅检查不写入；存在漂移时退出码 1。",
    )

    p_connect = sub.add_parser("connect", help="一次接入源码 MCP 与原地 Skill 目录引用。")
    p_connect.add_argument(
        "--client", nargs="+", choices=("cursor", "claude-code", "codex", "antigravity", "all"),
        default=["codex"], help="可选择多个客户端，all 一次接入四个客户端。",
    )
    p_connect.add_argument("--check", action="store_true", help="只读核对路径与接入状态。")
    p_connect.add_argument("--skills-only", action="store_true", help="只建立 Skill 链接。")
    p_connect.add_argument("--skills-dir", help="单客户端的实际 Skill 父目录。")
    p_connect.add_argument("--config", help="单客户端的实际 MCP 配置文件。")
    p_connect.add_argument(
        "--link-mode", choices=("auto", "symlink", "junction"), default="auto",
        help="默认符号链接；Windows 缺少链接特权时 auto 使用目录 junction。",
    )

    args = parser.parse_args()

    if args.cmd == "plugin":
        import json

        from vivado_mcp.plugin import create_plugin

        try:
            print(json.dumps(create_plugin(args.client, args.output), ensure_ascii=False, indent=2))
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "ila-analyze":
        from vivado_mcp.ila_analysis_cli import run_ila_analysis_cli

        sys.exit(run_ila_analysis_cli(args))

    if args.cmd == "ila-waveform":
        import json

        from vivado_mcp.analysis.ila_waveform import read_ila_waveform

        try:
            result = read_ila_waveform(
                args.file, [] if args.catalog else args.signal,
                args.start_tick, args.end_tick, args.offset, args.limit, args.expected_sha256,
            )
        except (ValueError, OSError) as exc:
            print(json.dumps({"status": "blocked", "error": str(exc)}, ensure_ascii=False))
            sys.exit(1)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0)

    if args.cmd == "debug-export":
        import asyncio

        from vivado_mcp.debug_bundle_cli import run_debug_export_cli

        try:
            code = asyncio.run(run_debug_export_cli(args))
        except KeyboardInterrupt:
            code = 1
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            code = 1
        sys.exit(code)

    if args.cmd == "debug-artifacts":
        from vivado_mcp.debug_artifacts_cli import run_debug_artifacts_cli

        try:
            code = run_debug_artifacts_cli(args)
        except (ValueError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            code = 1
        sys.exit(code)

    if args.cmd == "debug-prepare":
        import asyncio

        from vivado_mcp.debug_prepare_cli import run_debug_prepare_cli

        try:
            asyncio.run(run_debug_prepare_cli(args))
        except KeyboardInterrupt:
            pass
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "debug":
        import asyncio

        from vivado_mcp.debug_cli import run_debug_cli

        try:
            asyncio.run(run_debug_cli(args))
        except KeyboardInterrupt:
            pass
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "monitor":
        import asyncio

        from vivado_mcp.monitor_cli import run_monitor_cli

        try:
            asyncio.run(run_monitor_cli(args))
        except KeyboardInterrupt:
            pass
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "console":
        import asyncio

        from vivado_mcp.console_cli import run_console_cli

        try:
            asyncio.run(run_console_cli(args))
        except KeyboardInterrupt:
            pass
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "connect":
        import json

        from vivado_mcp.connect import connect_clients

        try:
            result = connect_clients(
                clients=args.client, check=args.check, skills_only=args.skills_only,
                skills_dir=args.skills_dir, config_path=args.config, link_mode=args.link_mode,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    # 无参数 或 "serve" → 启动 MCP server（默认经薄壳代理以支持免重启热重载）
    if args.cmd in (None, "serve"):
        if _should_use_proxy(
            worker=bool(getattr(args, "worker", False)),
            no_proxy=bool(getattr(args, "no_proxy", False)),
        ):
            from vivado_mcp.mcp_proxy import run_vivado_mcp_proxy

            sys.exit(run_vivado_mcp_proxy())

        from vivado_mcp.server import mcp

        mcp.run(transport="stdio")
        return

    if args.cmd == "report-summary":
        from vivado_mcp.report_summary_cli import command_report_summary

        sys.exit(command_report_summary(args.dir, json_output=args.json))

    if args.cmd == "init-project":
        import json

        from vivado_mcp.project_scaffold import scaffold_vivado_project

        try:
            res = scaffold_vivado_project(
                args.project_dir,
                part=args.part,
                project_name=args.name,
                top_name=args.top,
                hdl_lang=args.lang,
                with_vitis=args.with_vitis,
                allow_existing_dir=args.allow_existing,
                create_xpr=args.create_xpr,
                vivado_path=args.vivado_path,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
        except (ValueError, FileExistsError, RuntimeError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "promote":
        import json

        from vivado_mcp.project_layout import LayoutError
        from vivado_mcp.project_scaffold import promote_artifacts

        try:
            res = promote_artifacts(
                args.project,
                files=args.files,
                label=args.label,
                note=args.note,
                overwrite=args.overwrite,
                write_sha256_manifest=args.sha256_manifest,
                run_name=args.run,
                normalize_xpr=args.normalize_xpr,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
        except (LayoutError, ValueError, FileNotFoundError, FileExistsError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "normalize-xpr":
        import json

        from vivado_mcp.project_layout import LayoutError
        from vivado_mcp.project_scaffold import normalize_xpr_project_path

        xpr = args.xpr or args.xpr_opt
        if not xpr or (args.xpr and args.xpr_opt and args.xpr != args.xpr_opt):
            print("[ERROR] 需要且只能指定一个 .xpr：位置参数或 --xpr <path>。", file=sys.stderr)
            sys.exit(2)
        try:
            res = normalize_xpr_project_path(xpr, check_only=args.check)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            if args.check and res["drifted"]:
                sys.exit(1)
        except (LayoutError, ValueError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "build":
        from vivado_mcp.build_cli import command_build

        sys.exit(command_build(args))

    if args.cmd == "local-batch":
        from vivado_mcp.local_batch import run_local_batch

        tclargs = args.tclargs[1:] if args.tclargs[:1] == ["--"] else args.tclargs
        try:
            sys.exit(run_local_batch(args.tcl, args.workspace, args.log, args.vivado_path, tclargs))
        except (OSError, ValueError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(2)

    if args.cmd == "version":
        print(f"vivado-mcp {__version__}")
        return

    if args.cmd == "versions":
        import json

        from vivado_mcp.config import list_vivado_installations

        report = list_vivado_installations()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(report["note"])
            for item in report["installations"]:
                selected = " [默认选择]" if item["path"] == report["selected_path"] else ""
                print(f"{item['version_from_path']:9} {item['path']}{selected}")
            if report["selection_error"]:
                print(f"[未选定] {report['selection_error']}")
        return

    if args.cmd == "profiles":
        import json

        from vivado_mcp.toolchain_profiles import list_toolchain_profiles, profiles_config_path

        items = list_toolchain_profiles()
        if args.json:
            print(
                json.dumps(
                    {"config_path": str(profiles_config_path()), "profiles": items},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"Profile 配置路径: {profiles_config_path()}")
            for item in items:
                env_note = (
                    f" env={','.join(item['env_keys'])}" if item["env_keys"] else ""
                )
                print(
                    f"  {item['name']:24} [{item['vendor']}] "
                    f"{item['vivado_path']}{env_note}"
                )
            if not items:
                print("  (未发现工具链 Profile)")
        return

    if args.cmd == "doctor":
        from vivado_mcp.doctor import format_report, run_doctor

        try:
            report = run_doctor(
                vivado_path=args.vivado_path,
                port=args.port,
                fix=args.fix,
                client=args.client,
            )
        except ValueError as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(2)
        print(format_report(report, as_json=args.json))
        if report.exit_code:
            sys.exit(report.exit_code)
        return

    if args.cmd == "install":
        from vivado_mcp.install import install

        try:
            install(vivado_path=args.vivado_path, port=args.port)
        except (FileNotFoundError, PermissionError, OSError) as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "uninstall":
        from vivado_mcp.install import uninstall

        try:
            uninstall(vivado_path=args.vivado_path)
        except (FileNotFoundError, PermissionError, OSError) as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(1)
        return


if __name__ == "__main__":
    main()

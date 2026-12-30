---
name: otter-vivado
description: 操作 AMD Vivado 工程、本地或远程综合与实现、查看真实进度和报告、诊断工程与约束；人和智能体共用本机会话或显式远程任务；指导智能体为消费者工程生成可视化。也支持无 Vivado 时读取 XPR、XCI、XDC 和已有报告。
---

# Otter Vivado

本 Skill 负责选择工作路径，当前 MCP 的工具 schema 负责参数与执行约定；CLI、MCP 和消费者可视化复用同一份 `vivado_mcp` 实现。使用客户端实际配置的工具前缀。读取指南或工程目录约定直接调用 `vivado_guide` / `get_project_layout`，不要猜宿主缓存的 JSON 路径。

本产品负责 Vivado 工程、执行、仿真、IP、状态与报告工具。RTL 设计和编码由 Coding 产品负责；此处保留已有检查器作为验证入口，并提供可以交给人用原生 Vivado GUI 继续操作的工程与证据。

**会话与编译（智能体易漏）**：`run_synthesis` / `run_implementation` 在**已有 session 的那一个 Vivado 进程**里 `launch_runs`，GUI 开着就是综合宿主，不是另占一份“编译名额”。不要为了编译再 `start_session(mode="tcl")` 开第二份。默认 `gui` 端口 9999：已有窗口则 attach 复用，换 `session_id` 也不会自动多开；要第二个独立 GUI 才用 `port=0`。同一 session 的 Tcl 串行，不同 session 才可并行。许可 seat 是 Xilinx 按 `vivado.exe` 进程计，插件不另设名额。

**多线程 / 多工程并发与防误停（严禁看到 `vivado.exe` 就全局停摆）**：
- **先查准入，不用 `Get-Process vivado*` 盲猜**：不要因 `Get-Process` 看到其他线程的 `vivado.exe`（含 `launch_runs` 派生的子 `vivado.exe`）就自行停工或放弃报表。先调只读 `get_build_summary()`（`<1 KB`），直接查看跨线程 `active_projects`（各在跑任务归属哪一个工程/worktree、读写模式、客户端与 PID）和 `concurrency` 裁决（`verdict`、`other_proj_ok`、`rec_jobs`）。
- **同工程写操作互斥，不同工程/只读/OOC 直接并行**：
  - **同一规范化 `.xpr` 工程目录写入**（`open_project`/`launch_runs`/`create_project`）：严禁并发写；`run_batch_tcl` 已内置跨进程原子单工程写锁，撞车时自动拦截并返回持有方 `job_id`/`watch_cmd`（可用该 `watch_cmd` 精确等它结束后再开工，无需手动 sleep 轮询）。
  - **不同工程目录 / 不同 git worktree / 独立隔离 `run_ooc_synth` / 只读 `open_checkpoint` 报表**（`report_power`、`report_qor_suggestions`、`report_high_fanout_nets` 等）：只要 `concurrency.other_proj_ok` 为 `true`（本机物理与提交内存充裕），**直接发起并行执行**，按 `concurrency.rec_jobs` 限制 `launch_runs -jobs`（只读 `.dcp` 报表用单线程即可）；`run_batch_tcl` / `run_ooc_synth` 会自动核对同工程锁与内存红线，安全时附带 `parallel_info` 直接放行。
- **已有报表直接用插件解析，不手写一次性 Python 正则**：从落盘 `*_utilization_*.rpt` 抽层级/模块资源，或离线解析 `control_sets*.rpt`、`high_fanout_nets*.rpt`、`power*.rpt`（含 Low 置信度 Vectorless 提醒与 Top 模块功耗）以及含方向拥塞表/`Place 30-487` 切片打包超限的日志，直接调用 `get_utilization_report(rpt_path=..., hierarchical=True, depth=4)`（自动识别报告类型）；读总览指标用 `get_build_summary(target=<.xpr/.runs>)`。

**目录与产物（每个工程先做一次，智能体易漏）**：开工先 `get_project_layout(project=<.xpr>)` 取约定；新建持久工程（无论正式应用或调试板工程、无论是否开 GUI）优先用 `scaffold_vivado_project`（CLI `vivado-mcp init-project`），保证无头与 GUI 创建产出 100% 同构的原生 `.xpr`。

- **完整工程 vs 临时单模块评估**：完整/调试工程必在工程根落盘原生 `<PRJ>.xpr`，`<PRJ>.srcs/sources_1/new/` 第一层放顶层 `<CHIP>_TOP.sv/.v`，子模块按功能分类；单模块资源/时序测试走 `run_ooc_synth` 临时隔离编译，测完仅保留脚本或指标摘要，不污染正式工程。
- **高危红线（严防清空 `.srcs/`）**：Vivado 对已有非空 `<PRJ>.srcs/` 执行 `create_project ... -force` 会**零警告静默删光整棵源码树**（而去掉 `-force` 又会报 `[Common 17-53]` 诱导加 `-force`）。`run_batch_tcl` / `run_tcl` / `safe_tcl` 已默认拦截此操作；已有 `.xpr` 一律用 `open_project`，仅有 `.srcs/` 需补建 `.xpr` 时用 `scaffold_vivado_project(..., allow_existing_dir=True, create_xpr=True)`（内置同盘原子暂存保树）或把临时派生构建的 `-out_dir` 隔离到独立空目录。
- **仿真隔离**：RTL TB 源码放 `<PRJ>.srcs/sim_1/new/`，仿真驱动脚本放 `scripts/sim/`，所有 xsim/Questa 运行产物（`work/`、`xelab.log`、`*.pb`）统一落 `<PRJ>.sim/`，严禁拉在工程根或塞进 `.srcs/sim_1/`。
- **覆盖与交付签出**：日常构建按 Vivado 原生 `.runs/.gen` 原位覆盖，不建工作树、工程副本或 `%TEMP%` 备份。需要留存或交付的固件（含留存 `.mmi`/`.xsa`）用 `promote_vivado_artifacts`（CLI `vivado-mcp promote`）签出到 `Download/`（多版本直接单层 `Download/<标签>/`，不套 `archive/`）并自动更新 `Download/README.md`（若已有 `manifest.sha256` 或传 `--sha256-manifest` 时同步更新标准 SHA-256 清单）；需要还原被 Vivado 改写的 `.xpr` 绝对 `Path` 时传 `normalize_xpr=True`（CLI `vivado-mcp normalize-xpr`）。
- **调试与清理**：过程文件（日志、串口记录、抓图、VCD、导出包）放 `Debug/<YYYYMMDD_主题>/`，关键结论追加到 `notes_file`（不造深层嵌套目录），用完随手移入 `trash_dir`（最近的 `99_垃圾堆`）并附清单；为 null 时留在 `Debug/`，不擅自删除。自写长期脚本放 `scripts_dir`。
- **禁止污染**：不创建 `.work`、`.vmcp`、`.otter` 等隐藏目录（工程根已被 `.gitignore` 且有仓库脚本约定的 `.work/` 在 `get_project_layout` 中降级为 `info` 提示）。不给 run 挂指向 TEMP 或工程外的 `TCL.PRE/POST`；`otter-vivado.toml` 不写死一次性日期垃圾堆路径。
- Vivado 自身的 `.Xil/.jou/.log` 落在会话 cwd，默认与 GUI 相同的 `%APPDATA%\Xilinx\Vivado`，无须再 `cd` 到仓根或 TEMP。

**会话选择**：9999 上的 GUI 已打开同一工程 → 复用。它属于别的工程或别的线程 → 不要 attach 后切换它的工程；用 `start_session(port=0)` 开独立实例，或用 MCP 托管批处理（见下）。等待构建用 `wait=False` 发起，再用 `wait_run(until=...)` 或 run monitor 快照；不要 sleep 循环调用 `get_run_progress`。

**独立 OOC 综合、Linux 优先卸载与批处理 Tcl（省本机压力、省 Token、禁 shell sleep）**：
- **重型编译优先卸载至 Linux 主机（减本机负载）**：当 `config/remote-hosts.local.json` 已配置 `"default_host"`（如 `"build-host"`）时，`run_batch_tcl(xpr_build={...})`（`from` 不为 `impl` 时）、`run_ooc_synth(...)`、`run-batch --flow xpr_build` 以及省略 `host` 的 `remote_build` 均**默认优先提交至该 Linux 主机**（SMB 共享目录在双模切 Wi-Fi 不可达时会在 1.5s 内自动无感回退纯 SSH/SCP 传输，不卡死、不报错；仅在未显式指定 `host` 且远端离线/工程含不可搬迁外部源码/缺对应版本时才自动回退本机并附 `remote_fallback_reason`）。需要本机 GUI/JTAG 或仅改 XDC 复用本机 `.runs/synth_1`（`from="impl"`）时传 `host="local"` 即可强制本机。多 Agent 协同中，**重型 Vivado 综合/实现/OOC 统一由宿主 `otter-vivado` 发往 Linux 主机，Codex 沙盒专注 RTL 修改与轻量仿真/检查，不在本机并发起多份重型 Vivado**。
- 无 `.xpr` 独立综合优先用 `run_ooc_synth`（1 次调用生成 Tcl、可选时钟约束并自动解析 WNS/TNS/WHS/THS、LUT/FF/BRAM/DSP 与去重告警，返回 < 2 KB 紧凑 JSON；默认优先走 Linux `default_host`，短任务在等待窗内完成时自动拉回报告，长任务返回 `watch_cmd`）；跑批处理 Tcl 脚本优先用 `run_batch_tcl`。
- **已有 `.xpr` 的综合/实现/出 bit 不手写 Tcl**：`run_batch_tcl(xpr_build={"xpr": ..., "from": "auto|synth|impl", "to_step": "write_bitstream", "export_xsa": false, "incremental": "keep|auto|off|<dcp>", "route_mode": "safe|fast_fallback|fast_bit_first", "route_threads": 4, "generics": {...}, "verilog_defines": {...}, "artifact_suffix": "", "host": "auto|local|<linux主机>"}, wait=False)`，CLI `run-batch --flow xpr_build --xpr X --from impl [--incremental auto] [--route-mode fast_fallback] [--host auto|local|<alias>] [--export-xsa] [--print-tcl]`。默认 `auto` 只在综合过期时重综；**只改实现约束（XDC 时序/位置）用 `impl`**（保留本机复用已综网表）；`write_bitstream` 后自动尝试导出同轮 `.mmi`（有 MicroBlaze/BRAM 映射时生效，普通 RTL 无害跳过），传 `generics`/`verilog_defines`/`artifact_suffix` 支持单工程多变体构建并在退出前还原原工程属性；`incremental=auto` 会在 `reset_run` 前自动把最新 routed DCP 快照到用户缓存目录复用（不污染工程目录）；Windows 2024.2 本机编译如需兼顾速度与防 `0xC0000374` 崩溃，可用 `route_mode=fast_fallback`（多线程试跑布线，遇堆崩溃自动 `reset_run -prev_step` 切单线程仅补跑布线，不重跑综合/布局）或 `fast_bit_first`（先写 `.bit/.ltx/.mmi` 后写 `.dcp`）。全编前确认用户同意。
- 写工程批处理启动前自动离线预检（缺文件/顶层/BD-IP 过期与将重综 OOC run/BD 版本不一致与疑似 locked IP/`ifdef` 与重复声明/增量 DCP，秒级无 Vivado）：`errors` 阻断返回 `preflight_blocked`，确认可忽略才 `skip_preflight=true`/`--no-preflight`；单独跑 `preflight_xpr` 或 `vivado-mcp preflight --xpr X [--from impl]`。
- 禁止用裸 shell `vivado -mode batch` + `sleep` 轮询！两条零浪费等待路径：
  - **推荐标准闭环（零 Token 精确自动唤醒 + 对话内实时微卡片）**：用 `run_batch_tcl(..., wait=False, goal="简述本次构建目的")` / `run_ooc_synth(..., wait=False, goal=...)` 秒级启动（Antigravity 对话内自动弹出零 Token 自刷新的实时进度微卡片，并附带 `?job=` 独立控制台深链接）；紧接着用宿主原生异步 shell 任务执行返回值里的只读 `watch_cmd`（`vivado-mcp watch --job <id>`，退出码 `0` 完成 / `2` 失败或早错 / `3` 卡死 / `4` 超时 / `5` 内存危急；`auto` 超时在健康运行时自动续挂至 7200s，无需反复 re-watch）——Vivado 结束或早错瞬间自动唤醒对话，**杜绝猜 `schedule` 闹钟时间或漏挂导致静默停掉**（只要 `still_running=true`，严禁仅回复纯文本结束本轮）；
  - **无 MCP 工具的子智能体 / Swarm Worker 标准 CLI**：直接执行 `python -B -m vivado_mcp run-batch --tcl <脚本> --goal "..."`（内置同工程锁、文件化 stdio 防管道死锁、控制台实时同步与异步 watch 进度，需后台托管时加 `--detach` 返回 `job_id` + `watch_cmd`）；**严禁**手写 Python 导入 `run_batch_tcl` 并在同一 `asyncio` 协程里套阻塞 `subprocess.run(watch)`。
  - **分段 MCP 续等（无异步 shell 宿主回退）**：`wait_run` / `get_batch_job` 内置 10s 进度心跳与自适应早醒，单次 `wait_seconds<=45` 避开宿主 60s `-32001` 超时。
- 综合完成后顺手核对 `[Synth 8-3848]`（未驱动网表接地，仿真通过时也可能潜伏）与异常资源量级，不擅加 `-no_srlextract` / `use_dsp="no"` 偏方掩盖问题。
- **国产兼容 / 多工具链与 Windows 内存护栏**：多版本或复旦微构建优先在 `%LOCALAPPDATA%\otter-vivado\profiles.toml` 配命名 Profile（`vivado-mcp profiles` 列出），在 `run_batch_tcl` / `run_ooc_synth` 传 `profile="..."` 自动隔离注入 `JFM_PATH` 等子进程变量，不污染宿主机；`run_batch_tcl` 自动剥离外部 `tcl_file` 的 UTF-8 BOM；`_fmk230t` 器件务必核对 `pblock_1` 真实利用率（`get_build_summary` 自动提取 `pblock_util` 或提醒补跑）；Windows 下 `mem_guard` 同时监控物理内存与虚拟提交上限（可用提交 `<6 GB` 时把 `launch_runs -jobs` 压到 `2`，防 `0xC0000374` 爆堆）。多 Agent 协同建议“宿主 `otter-vivado` 跑 EDA，Codex 沙盒并行跑纯 RTL/报表审计/仿真”。
- **工具链烟测与硬件 JTAG 边界**：验证新工具链、国产变体或远端主机通道时，**先跑最小 RTL 烟测验证闭环**，通过后再上极限大工程，禁止直接拿满载全片工程当探针。烧录/硬件连接前插件会只读检测本地 `hw_server` 的厂商/版本冲突（如原厂 2024.2 与复微 2022.1/2018.3 共抢 `3121`），冲突时只报错提示、绝不静默强杀其它会话。遇 JTAG 扫描/链路异常（如 `incomplete IR length`、`DR shift`、找不到目标/器件）时，**第一时间向用户如实报告原始现象，优先建议核查供电/线缆或重新上下电；如需尝试降低 JTAG 频率排查，须先征求用户同意并在恢复后设回原频率**，不要未经说明静默降频。
- 省 Token 签核与跨 Agent 观测：优先调用 `get_build_summary()`（`<1 KB` 列跨客户端会话/批处理/内存）或 `get_build_summary(target=<.xpr/.runs/OOC>)`（`<700 B` 返回 WNS/TNS/WHS/THS/WPWS、LUT/FF/DSP/BRAM/URAM、Synth 8-3848、DRC、功耗与 `.bit/.ltx/.xsa`）；Windows Vivado 2024.x 若在 route 后自动 `report_power` 处静默退出，传 `run_implementation(..., skip_route_power_report=True)` 续跑。
- **IP 无关安全创建与配置（免手写盲猜 Tcl）**：查看已有 `.bd` 拓扑/IP 参数/地址映射先用纯离线 `parse_bd(file_path=..., cell=..., filter_keyword=...)`（零 Vivado 启动，毫秒级，禁止为只读探测连开多轮冷 batch）；修改 BD 或配置任意独立 IP (`.xci`) 前，优先复用单个持久会话并用 `discover_ip_params(vlnv=..., filter_keyword=...)` 在缓存沙盒查清真实 VLNV、当前器件支持与 `CONFIG.*`（不污染工程目录）；创建/修改时优先用 `configure_ip(name=..., vlnv=..., config={...})` 单次完成器件预检、参数拼写纠错、原子写入、强制回读验真（`EXACT`/`NEAREST`/`REVERTED`）、静默忽略与使能开关漏开检测，并直接拿回可复现 `tcl_snippet`（批处理脚本亦可直接 `source` 内置 `otter_ipcfg.tcl`）。导出 `.xsa` 硬件平台优先用 `export_hardware(output_path=..., include_bit=True)`（自动返回路径、字节数与 SHA256，并在误指未初始化 `Vitis/` 根目录时预警）。
- 需要可视化或零 Token 检视离线 `.xpr`/`.runs`/OOC 目录与全部 Agent 运行时（含命令行直启的外部活跃 Vivado 构建、后台残留一键清理与按模块层级资源占用树），使用独立常驻本地 Web 控制台 `http://127.0.0.1:18765/`（桌面双击 `Otter Vivado 控制台` 或调用 `open_vivado_console(open_browser=True)`，不占用 IDE 侧栏）。查看按模块资源细分可在活会话或离线 `.rpt` 直接调用 `get_utilization_report(hierarchical=True, depth=3)` / `get_utilization_report(rpt_path=...)`，`run_ooc_synth` 亦默认产出 `utilization_hier.rpt`。完整 `.rpt` 与长日志留给控制台按需预览，不在对话里倾倒大段原始报告。
- **板端部署包与外出联调**：向 `18765` 的 **Board 部署** 或 **UU 远程** 边端交付时，按 [部署包规范](../../docs/BOARD_BUNDLE_SPEC.md)（`otter.board_bundle.v1`，单目录白名单忽略杂文件、可选 `commands` 快捷命令与 `test_status`/`README.md` 测试说明、默认不锁 SHA-256 支持热替换）出包；手机热点外出联调见 [外出联调指南](../../docs/FIELD_DEBUG_UU.md)。

可视化职责：本插件提供接口、状态数据与生成方法，智能体为具体消费者工程生成页面和
交互。页面、布局、主题、业务控件语义保存在消费者工程；已有内置网页仅为可选参考实现，
不作为使用工具的前提。不要为了一个工程的风格需求改库内 `web/`。

## 只读当前任务需要的参考

以下路径相对于本 Skill 目录，包括通过符号链接加载时；不相对于用户工程。按需读取，不预先加载全部参考。

| 用户目标 | 读取内容 | 已有入口 |
|---|---|---|
| 接续工程、综合、实现或导出 XSA | [workflows.md](references/workflows.md#工程与构建) | `list_sessions`、`start_session`、`run_synthesis`、`run_implementation`、`export_hardware` |
| 独立 OOC 综合与托管 Batch Tcl | [workflows.md](references/workflows.md#独立-ooc-与批处理-tcl) | `run_ooc_synth`、`run_batch_tcl`、`get_batch_job` |
| Linux 远程构建、原生 Tcl、队列与结果交付 | [远程构建](../../docs/REMOTE_BUILD.md)、[原生 Tcl](../../docs/REMOTE_TCL.md) | `remote_build` MCP、`run_batch_tcl(xpr_build={host})`、`vivado-mcp remote` 与 `18765` 控制台 |
| 看进度、日志、报告或 Vivado 控制台 | [workflows.md](references/workflows.md#进度与报告) | `open_vivado_console`、`open_run_monitor`、`get_run_snapshot`、`get_run_progress` |
| 按工程生成页面/可视化 | [visualization.md](references/visualization.md) | 状态/报告 JSON、`DebugService`；可选参考页 |
| 调试构建与产物交付 | [debug-delivery.md](references/debug-delivery.md) | 已有构建工具、`export_debug_bundle`、`check_debug_artifacts` |
| 工程控件、枚举、定点数、单位与预设 | [controls.md](references/controls.md) | `resolve_debug_controls`、`write_debug_control` |
| 本地实验、倒计时、动作标记、暂停/重做 | [experiment.md](references/experiment.md) | `create_debug_experiment`、`get_debug_experiment`、`debug_experiment_action` |
| 采样分析、状态/握手检查、下一轮取证 | [analysis.md](references/analysis.md) | `analyze_ila_capture`、`read_ila_waveform`、`debug_action` |
| 采样导出、离线 VCD、生成消费者波形页面 | [waveform.md](references/waveform.md) | `debug_action(export_ila)`、`read_ila_waveform` |
| 人机共用 ILA/VIO 板上调试、生成工程控件 | [hardware-debug.md](references/hardware-debug.md) | `open_debug_panel`、`get_debug_snapshot`、`debug_action` |
| 交付工程给人用 GUI 接续 | [workflows.md](references/workflows.md#原生-gui-交接) | 工程路径、实际会话、文件与报告证据 |
| 分析失败、约束或 IP；创建/安全配置 IP；无 EDA 摸底 | [workflows.md](references/workflows.md#诊断与离线分析) | `parse_bd`、`parse_xpr`、`discover_ip_params`、`configure_ip`、`inspect_ip_params`、`compare_xci`、`get_critical_warnings`、`xdc_lint` |
| 判断报告可信度、核对版本或查官方资料 | [evidence-and-docs.md](references/evidence-and-docs.md) | 当前 Vivado 帮助、本地官方文档、AMD 官方站点 |
| 比较或配合 AMD Ross | [ross.md](references/ross.md) | 两套产品按任务并列选择 |

先从工程、已有会话和文件中发现输入，再补无法发现的信息。本地执行明确工程、实际 Vivado 版本、session、run 与目标阶段；远程执行明确主机配置、workspace、工程/清单与 handle，不套本地会话字段。所有完成结论都带真实状态或产物依据。

远程任务优先通过 `remote_build` MCP 工具（`hosts/probe/submit/run_tcl/status/fetch/logs/cancel`，省略 `host` 时自动采用 `default_host`）、`run_batch_tcl(xpr_build={xpr, host, tool_profile})`、`run_ooc_synth(..., host=...)` 或 CLI `vivado-mcp remote` / `run-batch --host` 执行，且工程、OOC 与自定义 `run_tcl` 均自动与 `18765` 桌面控制台同步（返回 `watch_cmd`，可直接挂 `vivado-mcp watch --remote <handle>` 后台等终态；`logs` 兼容 `options.lines` 别名）。支持命名多变体 `tool_profile` + 可选 `env` 注入、SMB 共享目录临时不可达时 1.5s 快速探测并自动回退纯 SSH/SCP 打包，以及按远端 `MemAvailable/SwapFree` 与器件档位自动限流防 OOM。先按任务区分本地离线检查与远程执行：`hosts` / `inspect` / `report --results` 纯离线不连 SSH；提交前自动运行本地秒级预检，查询远端、取回和清理沿用任务已有的主机与动作授权。上表的产品 `docs/` 从 Skill 链接的真实目标定位仓根后读取。

## 原地接入与持续运行

已有接入直接使用；Codex 原生插件的引导入口通过只读 `vivado_guide` 取得本文件与按需参考。普通指南更新按次读取，不能因读取本 Skill 再创建一份普通 Skill/MCP 入口。

首次接入或改变源路径时，查看源根 `docs/SOURCE_CONNECTION.md` 选择 Codex 插件壳或现有 `connect` 源码引用；其它脚手架使用同源 CLI/MCP 与 Skill 引用，不复制业务。原生 GUI attach 与现场步骤见仓库 `docs/RUN_MONITOR.md`，从返回的源根或 Skill 链接真实目标定位仓库。

Skill 在下一次读取时使用新内容；Python 模块和模型上下文在实际加载边界更新。活动构建继续使用现有会话，重载 MCP 留到空闲时。刷新面板、查询或源码更新不应触发停止、reset、重跑或替换会话。一次接入不等于修改 Vivado init Tcl；真实设备操作需要明确授权。

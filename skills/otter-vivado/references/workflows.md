# Vivado 任务路径

按任务选择下列路径。工具的完整参数、默认值和版本差异以当前 MCP schema 为准；这里不维护第二份 schema 或执行脚本。

## 工程与构建

1. 读用户工程已有说明；用 `list_sessions` 查看现有会话，用 `get_project_layout` 取目录约定（见 SKILL 开头）。已有 `.xpr` 可先用 `parse_xpr` 离线确认器件、顶层、文件集和 run 名称。
2. 需要执行时复用正确的会话。没有会话时选择 `start_session` 的 `gui`、`tcl` 或 `attach` 模式，记录实际 `vivado_path`；`cwd` 默认与 GUI 一致，一般不必传。`gui` 默认端口 9999：已有 vmcp GUI 则 attach，**不**再开窗口；换 `session_id` 也不会自动多开。若该 GUI 打开的是别的工程或正被别的线程使用，不要切走它的工程，改用 `port=0` 独立实例或 CLI 隔离批处理。`attach` 需要目标 GUI 已有本仓 TCP 协议。
3. 用 `get_project_info` 与 `run_tcl(command="version -short")` 核对工程和版本。仅在尚未打开目标工程且会话可用时打开工程；含特殊字符的路径用 `safe_tcl` 参数模板。不要为了看进度切走用户当前工程。
4. 明确本次目标：综合、布局布线或生成 bitstream。读取当前 run 状态，沿用实际 run 名称和**同一个** session ID 在该 Vivado 里 `launch_runs`。GUI 开着即可综合，不要另开 `tcl` 会话占第二进程。运行中直接转观察路径。
5. 发起已授权综合或实现时使用异步入口，避免让模型一直等待：

   ```text
   run_synthesis(run_name="synth_1", session_id="default", wait=False)
   open_run_monitor(run_name="synth_1", target_step="synth_design", session_id="default")
   ```

   综合目标真实完成后，按请求启动实现：

   ```text
   run_implementation(run_name="impl_1", session_id="default", wait=False)
   open_run_monitor(run_name="impl_1", target_step="route_design", session_id="default")
   ```

   上面名称仅为示例；替换为第 1–4 步核对的对象。返回 job ID 表示已提交，成功结论来自后续状态与产物。

6. 使用下一节核对终态。生成 bitstream 是单独的构建目标，长时间生成用 `generate_bitstream(wait=False)` 后接 `wait_run(until="write_bitstream")`；需要交付给 Vitis 的 `.xsa` 直接调用 `export_hardware(output_path=..., include_bit=True)`（自动返回路径、字节数与 SHA256，并在指向未初始化 `Vitis/` 根目录时预警）。生成文件与 `program_device` 写入硬件是不同操作，设备操作需明确授权。需要保留的版本复制到 `download_dir` 并写说明，Vivado 原生输出继续覆盖。

同一 Vivado Tcl 会话顺序执行命令。长任务期间让已有运行继续，观察超时后保留 session/run，继续读状态；无需为取得结果重新 launch。

## 独立 OOC 与批处理 Tcl

1. **无需 `.xpr` 的快速综合**：直接调用 `run_ooc_synth(top=..., part=..., files=[...], clock_port=..., clock_period_ns=...)`，无需手建临时工程、`.work` 或批处理脚本。
2. **自定义批处理 Tcl**：调用 `run_batch_tcl(tcl_file=... | tcl_content=...)`，不要在 shell 中裸跑 `vivado -mode batch` 并用 `sleep` 轮询。严禁对含非空 `<PRJ>.srcs/` 的工程根执行 `create_project ... -force`（Vivado 会静默清空整棵 `.srcs/`，工具已默认拦截；已有 `.xpr` 用 `open_project`，已有 `.srcs/` 补建 `.xpr` 用 `scaffold_vivado_project` 安全保树模板或将临时构建隔离到空目录）。
3. **零浪费等待、防超时与可视进度**：
   - **后台零 Token 自动唤醒**（Antigravity / Codex / Claude）：用 `vivado-mcp watch --job <id>` / `--run-dir <path>` / `--xpr <path>`（自适应工程规模阈值，退出码 `0/2/3/4/5` 对应完成/早错或失败/卡死/超时/内存危急）。
   - **MCP 同步等待**：`run_ooc_synth` / `run_batch_tcl` / `get_batch_job` / `wait_run` 内置 10s 进度心跳、自适应 `stall_seconds` 与早错/卡死/内存早醒，完成后自带紧凑签收摘要（WNS/TNS/WHS/THS、LUT/FF/BRAM/DSP 与去重告警），超时不杀 Vivado，可再用 `get_batch_job` / `wait_run` 续等。跨宿主防 MCP `-32001` 单次超时建议传 `wait_seconds<=45` 分段续等；发起长耗时批处理构建时顺手调用 `open_vivado_console` 或给出控制台 URL，避免用户侧无进度提示。
4. **CLI 场景**：纯命令行或自动化流水线仍可使用 `vivado-mcp local-batch` / `build --target local`。
5. **综合后核对**：顺手核对 `[Synth 8-3848]`（未驱动网表接地，仿真通过时也可能潜伏）与异常资源量级，不擅加 `-no_srlextract` / `use_dsp="no"` 偏方掩盖问题。

## 原生 GUI 交接

用户需要新建且可由 GUI 接续的持久工程（完整应用或调试板工程）时，无论是否有 GUI，默认使用 `scaffold_vivado_project`（CLI `vivado-mcp init-project`）创建原生磁盘 Project Mode：根下必有 `<PRJ>.xpr`，`<PRJ>.srcs/sources_1/new/<CHIP>_TOP.sv/.v` 在第一层，子模块按功能分类，仿真运行产物落 `<PRJ>.sim/`，交付签出走平铺 `Download/`（多版本直接单层 `Download/<标签>/`，不套 `archive/`）并更新 `Download/README.md`。单模块资源/时序评估走 `run_ooc_synth` 临时隔离编译，不污染正式工程。可运行极简样例仍是仓库 `examples/progress/create_demo.tcl`，现有工程保留其原组织方式。

Windows 本机操作优先使用用户实际安装的 Vivado GUI。交付时记录可打开的 `.xpr` 路径，或非工程流的 `.dcp`/重建 Tcl、源码与约束位置；同时给出 Vivado 版本、part/top、会话和完成阶段。检查外部文件引用是否仍可用，不把临时目录、浏览器 URL 或聊天记录当作唯一工程交付。

GUI 使用已有 `start_session` 的 `gui`/`attach` 模式和 Vivado 工程命令，具体步骤读取仓库 `docs/HUMAN_GUI_WORKFLOW.md`（从 Skill 链接真实目标定位仓库）。打开工程、Block Design、原理图与波形使用原生 GUI；网页面板读取同一 run 的状态、日志与报告。界面能打开、目标阶段完成、时序通过与功能正确分别留证据，未在真实 Windows/Vivado 执行的项目明确列为待测。

发现需要 RTL 功能修改时，将原始消息、源文件位置与复现条件交给负责该设计的 Coding 工作流；Vivado 工具侧继续提供项目操作与复测能力。已有 `.xpr`/源码不可因交付目的被自动重建或覆盖。

## 进度与报告

需要跨 Agent 可视化总览（本地 Runs、跨客户端线程、Batch/OOC 任务、主机内存/孤儿进程与离线 `.xpr`/`.runs` 检视）时，Antigravity 使用原生侧栏「Vivado 控制台」（`open_vivado_console()`），Codex / 浏览器客户端传 `open_vivado_console(open_browser=True)` 在本机共享端口 `http://127.0.0.1:18765/` 打开同款控制台；模型侧快速查跨 Agent 状态或单目标签核指标优先用 `get_build_summary()`（`<1KB` / `<700B` JSON），Windows Vivado 2024.2 如遇 route 后自动 `report_power` 静默退出可用 `run_implementation(..., skip_route_power_report=True)`。需要单 run 独立本机 HTTP 面板时，`open_run_monitor` 返回本机 URL；`get_run_snapshot` 读取同一缓存。两者只登记/读取观察器，不启动构建。首次 `waiting` 允许等待采样；`busy`、失联或错误时先看最后成功采样时间，保留原始原因。

判断顺序：

1. 核对 session、run、目标阶段与 `connection`、`observed_at`。
2. 读取 Vivado 原始 STATUS、PROGRESS 和日志。PROGRESS 缺失即未知，不根据时间、日志行数或动画推算。
3. 区分目标完成、失败、取消与仅中间阶段完成：place 完成不代表 route 完成，route 完成不代表 bitstream 完成。
4. 查看报告来源与陈旧、设计不匹配等标记。面板中的文件只是该 run 目录中的候选报告，不能仅凭时间较新确认它属于本轮。

`get_run_progress` 适合单次状态查询；要等到某阶段或结束，用 `wait_run(run_name, until, timeout_seconds)` 在服务端等待，不要 sleep 后反复查询。它报告子进程静默退出时，诊断会自动采集线程数、Vivado_init.tcl 和事件日志，先看诊断结果，再按其推荐动作处理或续跑。重复刷新优先使用快照，避免用户界面和模型各自密集查询 Tcl。面板扫描文件数量、大小、日志窗口都有边界；完整规则见仓库 `docs/RUN_MONITOR.md`，摘要里的 0 条错误不代表完整日志无错误。

运行状态与报告各自采样；`reports_status` 为 loading/error/stale 时可能显示旧报告，应同时核对 `reports_observed_at` 和 `reports_source`。慢报告不会阻塞 STATUS 更新。不再需要面板时用 `close_run_monitor` 释放指定 session/run/目标的观察器；它不停止 Vivado 或 run。只关浏览器标签会保留观察器以便再看。

需要重新生成时序或资源报告时，先等会话空闲，核对当前打开的 design。`get_timing_report`、`get_utilization_report` 和 `get_io_report` 针对当前 design；异步构建完成并不自动证明当前 design 就是该 run。确认目标后显式打开相应已完成 run，再调用报告工具。面板仅浏览已有报告，不隐式执行 `open_run` 或 `report_*`。

报告结论按 [evidence-and-docs.md](evidence-and-docs.md) 留证据。`completed` 表示请求阶段完成，时序、资源、约束和功能是否满足需求分别验证。

## 诊断与离线分析

| 当前证据/目标 | 工具与后续动作 |
|---|---|
| 综合/实现失败或关键告警 | 先保留快照中的首个相关错误与日志路径，再用 `get_critical_warnings` 查询明确的 run；它会把诊断快照写到用户缓存（不在工程里建 `.vmcp`），支持下次对比。读对应真实源码/XDC 后提出修复，再重跑受影响阶段验证。 |
| 正在运行或只允许观察 | 使用快照/已有日志。`get_critical_warnings` 的 `sim_*` 模式在特定失败下可能回退执行仿真批处理，不作为纯只读轮询。 |
| XDC 引脚、IOSTANDARD、时钟问题 | `xdc_lint(xdc_paths=[...])` 可离线检查。`xdc_auto_fix(dry_run=True)` 可生成候选补丁；依据实际板卡、电压和时钟核对后再按已授权修改范围应用，默认值不是板卡事实。 |
| 创建、发现或安全配置任意 IP / BD cell | 先用 `discover_ip_params(vlnv=..., filter_keyword=...)` 核对当前器件支持与真实 `CONFIG.*`（沙盒探针自动清理，不污染工程）；再用 `configure_ip(name=..., vlnv=..., config={...})` 统一创建或修改独立 `.xci` 与 `.bd` 节点，自动检查拼写、合法区间、回读值（`EXACT`/`NEAREST`/`REVERTED`）、静默忽略与使能开关漏开，并返回可复现 `tcl_snippet`（支持 `dry_run=True` 离线预览）。 |
| IP 参数差异或修改未生效 | 活会话用 `inspect_ip_params`（支持 `.xci` 与 BD cell）或 `discover_ip_params(instance_name=...)` 读回实际配置；两个 `.xci` 文件用 `compare_xci` 离线对照。写入成功还需核对读回值与使能开关，必要时在已授权范围生成/验证 IP。 |
| 无 Vivado 的工程摸底 | `parse_xpr`（含 `BD_wrapper` 双路径/重复 HDL 冲突预检）、`parse_bd`（零 Vivado 离线查 `.bd` 的 IP/参数/端口/网线/地址映射，避免为探测连开多次冷 batch）、`compare_xci`、显式路径的 `xdc_lint` 读取已有文件；`parse_bit_header` 和 `parse_ltx` 可核对已有产物。它们不证明综合、实现或硬件通过。 |
| 已授权修改 RTL 的快速语法检查 | `verilog_compile_check` 使用已安装的 iverilog/verilator；SKIP 记录为未执行。结果不能代替 Vivado 综合与功能验证。 |

遇到版本相关 Tcl/报告格式、工具崩溃或许可/库问题，按官方文档路径核对具体版本和错误签名。修复结果用同一输入与受影响阶段复测，记录消除、保留和新增问题。没有 EDA 时继续文件分析及可执行步骤准备，将必须现场验证的命令、前提和通过条件具体列出。

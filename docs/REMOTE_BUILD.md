# 远程 Vivado 构建

`vivado-mcp remote` 从本机发起 Linux Vivado 批处理，沿用原 `fpga-remote` 的工程快照、原生 Tcl 任务、主机排队、状态、报告和结果交付。它使用 `vivado_mcp.remote_build`，不启动本地 GUI/TCP 会话。已通过 MCP 工具 `remote_build`（`action=hosts/probe/submit/run_tcl/status/fetch/logs/cancel`）、`run_batch_tcl(xpr_build={..., host: ..., tool_profile: ...})`、`run_ooc_synth(..., host=...)`、CLI `run-batch --flow xpr_build|--tcl --host <alias|auto|local>`、`vivado-mcp watch --remote <handle>` 以及 `127.0.0.1:18765` 桌面控制台统一接通（工程、OOC 与原生 Tcl 远端构建记录均自动同步到本地控制台，支持实时查看状态、远端日志与一键取回产物）；不把本地会话的 `run_tcl` 当作远程入口。

顶层配置可选 `"default_host": "<alias>"`（与主机级 `"default_vivado_profile"`），启用后 `run_batch_tcl(xpr_build=...)`（非 `from="impl"`）、`run_ooc_synth` 与省略 `host` 的 `remote_build` 均默认优先卸载至该 Linux 主机（传 `host="local"` 强制本机；仅未显式指定 `host` 且远端离线或不兼容时自动回退本机并回报 `remote_fallback_reason`）。配置了 `shared` 但 SMB 临时不可达（如拔网线切 Wi-Fi 双模）时，会在 1.5s 端口探测后自动无感回退至纯 SSH/SCP 打包与拉取，不卡死。

`tools.vivado` 除兼容纯版本号路径（如 `"2024.2": "/tools/..."`）外，还支持同版本多变体命名 Profile 与可选子进程 `env` 注入（如 `"2022.1-fmk230t": {"root": "...", "version": "2022.1", "env": {...}}`），通过 `--tool-profile` 或 `options.tool_profile` 选择。`probe` 与提交前自动采集远端 `MemAvailable` / `SwapFree`，对 UltraScale+ 等高内存器件在 32 GiB 级主机上自动收敛 `-jobs` 并在可用内存+Swap 过低时拦截防 OOM。

## 本机入口与配置

在产品私有 Python 环境安装本仓后，使用 `vivado-mcp remote --help`，或 `python -m vivado_mcp.remote_build --help`。Windows 未激活环境时可直接使用 `.venv\Scripts\vivado-mcp.exe`；不依赖固定 Python 版本的 PowerShell 包装器。客户端接入另行安排，运行 CLI 不要求先注册 Skill/MCP/Plugin。

源码安装默认读取产品根 `config/remote-hosts.local.json`，该文件被 Git 忽略。`--config <文件>` 优先于环境变量 `OTTER_VIVADO_REMOTE_CONFIG`，后者优先于默认路径。参考 [无私人信息的样例](../config/remote-hosts.example.json)，填入已确认的主机、工具及共享映射；样例不是可用主机配置。wheel 在另一位置使用时，显式指定自己的配置。主机配置不进入 wheel、源码提交或客户端受管缓存。

`inspect` 和 `report --results` 仅操作明确的本地输入，不需要主机配置、不调用 SSH/SCP。`hosts` 只读配置；`probe` 才查询远端。远程执行仍使用已有系统 `ssh/scp` 和调用方配置的 SSH alias，不读写私钥，不自动安装系统工具或修改 SSH 配置。

```text
vivado-mcp remote inspect --project /path/to/project --json
vivado-mcp remote report --results /path/to/results --instance top/dut
vivado-mcp remote --config /path/to/private-hosts.json run --host example --workspace task-a --project /path/to/project --target synth
vivado-mcp remote --config /path/to/private-hosts.json run-tcl --host example --workspace task-a --manifest /path/to/job.json
```

## 已有流程与交付

| 入口 | 实际作用 |
|---|---|
| `run` / `build` | `.xpr + .srcs` 独立快照；显式 `synth/route/bitstream`，支持匹配的 routed DCP 增量参考与可选 `generics`/`verilog_defines`/`artifact_suffix` 变体覆盖；自动回收 `.bit/.ltx/.mmi/.xsa` 与 `control_sets.rpt`/`high_fanout_nets.rpt`/`power.rpt` |
| `run-tcl` | 按清单复制输入闭包并执行原生 Tcl，不转换为 project mode；见 [原生任务](REMOTE_TCL.md) |
| `status/logs/list/cancel` | 查询同一 handle 的排队、进程状态和日志；`cancel` 安全终止运行中进程树并置 `CANCELLED`；可配合 `vivado-mcp watch --remote <handle>` 等终态 |
| `fetch` / `report` | 共享结果或 SCP 包交付；只读报告按实际命令、Design State 和实例范围解析 |
| `clean/purge/prune/workspace-clean` | 既有范围检查、活动任务保护与清理语义；`workspace-clean` 默认预览，`--yes` 才删除 |

构建任务沿用 `--workspace`；未指定时可读现有 `CODEX_THREAD_ID`，其它环境显式给名称。主机队列一次运行一个构建，`--jobs` 是该构建的并行度。CLI 退出不取消已经脱离的 runner；同一任务的日志和交付仍用实际 handle 接续。

工程模式只接收可搬迁的顶层 `.xpr` 与匹配 `.srcs`，拒绝未纳入的外部源码引用。共享映射存在时在 Linux 本地快照中构建，再发布到独立结果区；无共享映射时工程流程与原生 Tcl 均自动使用 SCP 归档与 SHA256 校验。配置和原工程保持权威，工具管理的 `fpga-remote` 生成区域不能作为原工程提交。

默认 `--remote-cleanup keep`。`run` 保存摘要并核对执行与交付后，才处理该次明确选择的 `trash/purge`；失败或缺少声明产物保留中间文件。清理不隐含在查询中，也不能凭合并授权执行任何主机动作。

归档解包要求解释器具备 `tarfile.data_filter`（Python 3.12+ 或带安全回补的版本）；缺少能力会在下载前明确拒绝，不回退到无过滤解包。共享文件交付与离线报告无需此解包能力。

## 结论与来源

进程成功、交付成功、时序/资源报告和板卡验证分别解释。原生 Tcl 的 `RUN_QUALITY=NOT_EVALUATED`，不从返回零推断综合/实现或签核。保存的报告可独立复核，不覆盖历史摘要；`--output` 只创建新 JSON 文件。

本次从本机 `fpga-remote@e6ff98c2ec5bea07e440d694fa35602aa32eb74f` 迁入，保留原核心、bash/Tcl 与回归资产，未并入带私人配置的旧 Git 历史。原完整历史和本机配置的恢复索引是工作区 `Backups/20261007_fpga_remote_merge/`，旧仓退出由工作区收口处理；它们不是运行依赖。产品 [TASK](../TASK.md)记录实际验证，主机/EDA/共享盘/板卡没有运行就是 **NOT_RUN**。

## SSH 连接超时与重试

host 配置可选增加以下字段（放在所选 host 对象中，不是顶层）：

```json
{
  "connect_timeout": 15,
  "connection_attempts": 3,
  "ssh_port": 2222
}
```

这只是字段片段；完整 host 的其它必填字段仍按[配置样例](../config/remote-hosts.example.json)
保留。这三个字段均为正整数，`ssh_port` 范围为 1–65535。

| 字段 | 作用 | 省略时 |
|---|---|---|
| `connect_timeout` | OpenSSH `ConnectTimeout`，每次建连/初始握手的超时秒数 | 普通 SSH/SCP 沿用系统 SSH 配置，工作区锁保留既有 10 秒 |
| `connection_attempts` | OpenSSH `ConnectionAttempts`，包含首次；3 表示最多重试 2 次 | 沿用 OpenSSH 配置；系统默认通常为 1 次 |
| `ssh_port` | OpenSSH `Port`，同时用于 SSH、SCP、工作区锁和日志跟随 | 沿用 SSH alias 的端口配置，未配置时为 22 |

只在建连阶段重试，不在 Python 层重放已发送的远端脚本。原来的操作总超时仍独立生效：
普通 SSH 默认 60 秒，probe 90 秒，传输/部分准备操作 300 秒；不是新的连接超时字段。
`run/run-tcl --timeout` 控制等待构建的时限。总操作时限可能先于建连重试耗尽。

连接失败/超时提供中文主机别名、端口选择、原始错误与排障建议；未显式设端口时提示
“SSH 配置值（未配置时为 22）”，不猜 alias 的真实端口。先核对网络/VPN、防火墙、
`ssh -v <主机别名>` 与密钥。SSH 操作超时不表示已提交的任务停止，先用原 handle 查询状态。

跨本地/远程的同清单入口与普通日志摘要见[批处理用法](USAGE.md#本地批处理与统一构建)。

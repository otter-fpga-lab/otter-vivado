# 板端部署包规范（`otter.board_bundle.v1`）

本规范定义 **Vivado 控制台（`18765` → `Board 部署`）**、**Vitis 后端（`18766`）** 与 **UU 远程边端代理（`otter-vitis field-agent`）** 共用的单目录交付包标准。所有智能体（Antigravity / Codex / Claude / WorkBuddy）在工程 `Download/<bundle_name>/` 出包时按本模板产出，可直接用于本机直烧、热替换与手机热点增量同步。

## 1. 标准目录结构与白名单原则

```text
Download/<bundle_name>/
├── board_bundle.json          # 清单（可选；推荐始终生成以记录命令与测试结论）
├── README.md                  # 出包说明与测试记录（可选；控制台自动展示，上限 16 KiB）
├── <name>.bit                 # FPGA 比特流（或 .pdi）
├── <name>.ltx                 # ILA / VIO 探针文件（可选）
├── <name>.elf                 # 固件 ELF（可选）
├── APP.bin                    # 裸二进制固件（可选；需在 target.app_load_addr 指定加载地址）
└── <qspi>.bin                 # QSPI / 启动镜像（可选）
```

**严格白名单规则（其余文件自动忽略）**：
- 目录内可以保留给人看的辅助文件（例如 `launch_dbg.bat`、抓图 `.png`、串口日志 `.log`、备注草稿等），**控制台扫描与 UU 热点增量同步只读取约定文件**：
  1. `board_bundle.json`
  2. `artifacts` 声明的产物（若未写 `artifacts` 字段或无清单文件，则自动发现目录顶层 `.bit` / `.pdi` / `.ltx` / `.elf` / `.bin`）
  3. 可选说明文件 `notes_file`（未指定时自动查 `README.md` / `BUNDLE_NOTES.md` / `NOTES.md`；增量同步上限 `64 KiB`，面板展示上限 `16 KiB`）
- 其他所有文件均**静默忽略**，并在界面徽章显示 `已忽略 N 个无关文件`，不会报错也不会在手机热点上浪费流量。
- **单目录隔离**：禁止 `..`、盘符或绝对路径逃逸出包目录。
- **默认不锁 SHA-256**：支持原地覆盖同名 `.bit` / `.elf` / `APP.bin` 直接热替换；仅在清单显式写 `"verify_sha256": true` 时才校验哈希。

## 2. `board_bundle.json` 标准模板

```json
{
  "schema": "otter.board_bundle.v1",
  "name": "k7_325t_dbg_27m_sns",
  "device": "xc7k325tifbg676-2L",
  "artifacts": {
    "bitstream": "k7_325t_dbg_27m_sns.bit",
    "probes": "k7_325t_dbg_27m_sns.ltx",
    "elf": null,
    "app_bin": null,
    "qspi_image": null
  },
  "target": {
    "soc_family": "microblaze",
    "processor_filter": "MicroBlaze*",
    "ready_poll": null,
    "app_load_addr": "",
    "app_entry_addr": "",
    "auto_resume": true
  },
  "console": {
    "jtag_uart": true,
    "uart_baud": 115200
  },
  "test_status": {
    "verdict": "PASS",
    "board": "K7-325T",
    "tested_at": "2026-12-16",
    "summary": "27M single 模式烟测与 JTAG UART 收发通过"
  },
  "notes_file": "README.md",
  "commands": [
    { "label": "帮助", "cmd": "help", "desc": "列出全部板端调试命令" },
    { "label": "状态", "cmd": "stat", "desc": "读取核心状态寄存器与链路锁定" },
    { "label": "复位计数", "cmd": "clr", "desc": "清零错误计数器" }
  ]
}
```

字段说明：
- `artifacts`：若后续打算往同一目录热替换 `.elf` 或 `APP.bin`，请直接填入文件名（或省略整个 `artifacts` 键走自动发现）；若显式写 `null`，扫描时会视为不包含该项。
- `test_status`：可选；支持对象（`verdict`: `PASS` / `PARTIAL` / `FAIL` / `NOT_RUN`）或短字符串。
- `notes_file`：可选；相对路径（不可越界）。未填写时自动读取顶层 `README.md` / `BUNDLE_NOTES.md` / `NOTES.md`。
- `commands`：可选，最多 `24` 条；每条至少包含非空 `cmd`，`label` 与 `desc` 可选。**Board 部署**页面的 **JTAG Console** 会自动生成一键快捷命令按钮（已连接时直接发送，未连接时填入输入框）。

## 3. `README.md` 标准模板

```markdown
# <bundle_name>

- **目标器件**：`xc7k325tifbg676-2L`
- **构建来源**：`<PRJ_NAME>` / commit `<short-sha>` / Vivado `2024.2`
- **用途**：一句话说明本包版本与验证目标

## 烧录与启动

1. 打开 `Otter Vivado` → `Board 部署`，点击 **浏览…** 选中本目录。
2. 点击 **Program & Run**（或出差时点击 **Sync & Program & Run**）。
3. 切到 **JTAG Console** 点击 **连接终端**（物理串口波特率 `115200`）。

## JTAG / 串口调试命令清单

| 命令 | 说明 | 期望输出示例 |
|---|---|---|
| `help` | 显示命令列表 | `Commands: ...` |
| `stat` | 读取状态寄存器 | `LOCK=1 ERR=0` |

## 实测状态与边界

- **结果**：`PASS` / `PARTIAL` / `FAIL` / `NOT_RUN`
- **已测项**：列出板卡型号、测试模式与核心现象
- **未测/已知限制**：列出未覆盖边界（例如某通道未接、高低温未测）
```

## 4. 智能体出包自检清单

- 仅在用户工程 `Download/<bundle_name>/` 单层目录内出包，不嵌套多余归档目录。
- 写清 `device`、真实产物相对路径（不要把待放的 `elf` 写死 `null` 若希望自动热替换）以及可复制的 `commands`。
- 在 `test_status` 与 `README.md` 严格区分实板 `PASS` 与离线/未测 `NOT_RUN`，严禁把“编译成功”写成“板测通过”。
- 若包含给人工使用的 `.bat` / 说明图等杂项，可安心留在同目录：工作台与 UU 增量同步会自动忽略它们。

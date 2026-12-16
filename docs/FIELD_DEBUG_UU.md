# 外出联调指南（UU 远程 + Vivado Lab Edition）

本指南适用于**主力机负责完整 Vivado/Vitis 构建与智能体协作，出差笔记本连接手机热点 + 开发板现场烧录/调试**的场景。无需额外安装 Tailscale/EasyTier/frp，直接复用现有 **UU 远程** 端口映射与终端模式。

## 1. 出差笔记本需要安装什么

**不需要**安装约 100 GB 的完整 Vivado/Vitis。只需准备：

| 组件 | 说明 |
|---|---|
| **AMD Vivado Lab Edition 2024.2** | 免费、免 License，约 1.5 GB；自带 `xsdb.bat`、`hw_server.exe` 与 Hardware Manager（ILA/VIO），可完成 `.bit` 烧录、`.elf`/`APP.bin` 下载与 JTAG Console |
| **UU 远程** | 复用现有软件，提供两项端口映射与应急终端（`term` 模式） |
| **Python 3.10+ 与 `otter-vitis`** | 轻量运行 `otter-vitis field-agent`，无需拉起 Vitis IDE 或完整工具链 |
| **`Otter-Uart-Full.exe`**（可选） | 有物理串口线时本地直看 UART |

## 能力分工矩阵（重本体在主力机，完整调试在边端）

| 能力 | 主力机（完整 Vivado/Vitis） | 出差笔记本（Vivado Lab Edition ~1.5 GB） |
|---|---|---|
| RTL 综合 / 布局布线 / 固件编译 / AI 协作 | 全部本机执行 | 浏览器远程操控主力机 `18765` |
| `.bit` / `.elf` / `APP.bin` 部署与热替换 | 生成并增量 gzip 同步 | 本地 `xsdb.bat` 直连 `127.0.0.1:3121` 烧录 |
| **JTAG Console**（MDM UART / DCC） | 双向文本收发 | 本地 `jtagterminal` 桥接，仅回传纯文本 |
| **Vitis 调试**（JTAG 扫描 / Halt / Resume / Reset / Registers / `mrd`/`mwr` / 非侵入 DAP） | 网页操作与分析 | 本地 `xsdb.bat` 实时执行 |
| **Vivado 硬件探针**（VIO 读写 / ILA 抓取） | 查看紧凑跳变波形表格 | 本地 `vivado_lab.bat` 抓取并保存完整 CSV，仅回传 `< 48 KiB` 压缩摘要 |

## 2. 两条 UU 远程端口映射规则

所有服务均严格绑定 `127.0.0.1` 回环地址，不监听局域网或公网网卡：

| 方向 | 规则 | 用途 |
|---|---|---|
| 主力机 → 笔记本 | 主力机 `127.0.0.1:18765` → 笔记本 `127.0.0.1:18765` | 笔记本浏览器打开统一工作台界面（`Vivado` / `Vitis 固件` / `Board 部署`） |
| 笔记本 → 主力机 | 笔记本 `127.0.0.1:18766` → 主力机 `127.0.0.1:18776` | 增量 gzip 同步 `board_bundle`、驱动笔记本本地 `xsdb` 烧录、双向 JTAG Console 文本 |

> **为什么不直接把 `:3121`（TCF / `hw_server`）穿透到手机热点？**  
> 在高 RTT 移动热点上远程通过 TCF 推送约 10 MB 的 `.bit` 容易出现分钟级卡顿甚至超时。改为“主力机按 SHA-256 增量 gzip 同步到笔记本沙箱目录 + 笔记本本地 `xsdb` 直连 `127.0.0.1:3121` 烧录”，重复只改固件（`APP.bin` / `.elf`）时跳过未变更 `.bit`，传输量和时延大幅下降。

## 3. 五分钟启动步骤

1. **在出差笔记本启动边端代理**（连接开发板 JTAG，确认 `hw_server` 可用）：

   ```powershell
   otter-vitis field-agent --port 18766 --token auto
   ```

   启动后终端会打印：
   - 本机沙箱目录（默认 `~/OtterFieldBundles/`）
   - 配对 `Token`（仅在启动时输出，后续 HTTP 接口绝不回显明文 Token）

2. **在 UU 远程配置上述 2 条端口映射**（若映射端口号不同，在控制台填写实际回环端口即可）。

3. **打开统一工作台**：
   - 在主力机或笔记本浏览器访问 `http://127.0.0.1:18765/?mode=board`；
   - 点击 **+ 添加 UU 边端**，填入：
     - 目标 ID（如 `laptop-uu`）
     - 回环映射地址：`127.0.0.1:18776`
     - 配对 Token：步骤 1 打印的值
   - 保存并切换后，顶部状态点变绿即表示链路连通。

4. **热替换部署与终端调试**：
   - 在“本机部署包目录”输入主力机本地 `board_bundle` 目录路径；
   - 首次点击 **Sync & Program & Run** 同步全部产物并烧录运行；
   - 仅修改固件后点击 **Sync & Reload App**，未变化的 `.bit` 自动跳过，仅压缩传输新 `.elf`/`APP.bin`；
   - 在下方 **JTAG Console** 点击 **连接终端** 即可通过 `jtagterminal -start -socket` 双向收发 MDM UART / DCC 文本。

> 应急/纯命令行场景下，主力机仍可通过 `uuyc-cli.exe` 的 `term` 模式直连笔记本终端。

## 4. 部署包约定（`otter.board_bundle.v1`）

- **单目录隔离**：所有产物（`.bit` / `.ltx` / `.elf` / `APP.bin` / 可选 `qspi_image`）均放在同一目录下，禁止 `..` 或越界路径。
- **`board_bundle.json` 可选**：无清单文件时会自动按扩展名发现目录内产物。
- **默认不强制 SHA-256 锁定**：原地覆盖同名 `.elf` / `APP.bin` 即可直接热替换；仅当清单显式设置 `"verify_sha256": true` 时才执行可选哈希校验。
- 裸 `APP.bin` 下载需在 `board_bundle.json` 的 `target.app_load_addr`（及可选 `app_entry_addr`）指定加载地址。

最小示例 `board_bundle.json`：

```json
{
  "schema": "otter.board_bundle.v1",
  "name": "my-board-app",
  "target": {
    "soc_family": "microblaze",
    "processor_filter": "MicroBlaze*",
    "auto_resume": true,
    "app_load_addr": "0x80000000"
  },
  "console": {
    "jtag_uart": true
  }
}
```

## 5. 无信号 / 离线单机兜底

若现场完全断网或不想连主力机，直接在出差笔记本浏览器打开：

```text
http://127.0.0.1:18766/
```

即可直接管理 `~/OtterFieldBundles/` 下已同步好的部署包，使用本地 **Vivado Lab Edition** 执行烧录与 JTAG Console 调试。

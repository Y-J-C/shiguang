<div align="center">

<picture>
  <img src="docs/assets/hero-banner.png" alt="拾光 Shiguang — 本地优先的个人桌面记忆与 AI 上下文助手" width="100%" />
</picture>

<br />
<br />

[![Release](https://img.shields.io/github/v/release/Y-J-C/shiguang?style=flat-square&label=%E6%9C%80%E6%96%B0%E7%89%88%E6%9C%AC&color=294c37&labelColor=e9ede0)](https://github.com/Y-J-C/shiguang/releases/latest)
[![Platform](https://img.shields.io/badge/Windows-10%20%2F%2011%20x64-3a6b4c?style=flat-square&labelColor=e9ede0)](#下载与安装)
[![OCR](https://img.shields.io/badge/%E7%A6%BB%E7%BA%BF%20OCR-RapidOCR%20PP--OCRv6-4c7c5c?style=flat-square&labelColor=e9ede0)](#核心特性)
[![Protocol](https://img.shields.io/badge/MCP-%E6%A0%87%E5%87%86%E5%8F%AA%E8%AF%BB%E5%8D%8F%E8%AE%AE-294c37?style=flat-square&labelColor=e9ede0)](#10-秒接入你的-ai-助手)
[![License](https://img.shields.io/badge/License-MIT-b8862d?style=flat-square&labelColor=e9ede0)](LICENSE)

<p>
  <strong>
    <a href="#下载与安装">立即下载（v0.2.0）</a>
    &nbsp;·&nbsp;
    <a href="#界面一览">界面一览</a>
    &nbsp;·&nbsp;
    <a href="#10-秒接入你的-ai-助手">10 秒接入 AI 助手</a>
    &nbsp;·&nbsp;
    <a href="#本地优先架构">本地优先架构</a>
    &nbsp;·&nbsp;
    <a href="https://github.com/Y-J-C/shiguang/releases/latest">更新日志</a>
  </strong>
</p>

</div>

---

## 为什么做拾光？

日常用电脑时，我们在 IDE、终端、浏览器、文档与聊天窗口之间频繁切换——**真正重要的上下文，往往散落在几分钟前的某一帧画面里。**

| 🔍 找回刚才的线索 | 🤖 让 AI 真正懂你在做什么 | 🔒 原图与索引绝不离开本机 |
| :--- | :--- | :--- |
| 忘了刚才那个报错、网页或代码片段在哪看过？输入关键词毫秒级搜出当时的画面与文字，或拖动时间线直接回到那一刻。 | 不用反复截图复制背景。通过标准只读 MCP 接入 Codex、Claude、Cursor、OpenClaw、Muse 等个人助手，按需读取授权上下文。 | 截图加密、离线中文 OCR 与全文检索全部在本机完成，零强制云服务、零账号绑定；默认四档隐私规则保护敏感窗口。 |

---

## 界面一览

<div align="center">
  <img src="docs/assets/preview-workspace.png" alt="拾光多屏时间线工作台预览" width="100%" />
</div>

- **多屏物理顺序回放**：自动按 Windows 物理从左到右排列并编号（`屏幕 1`、`屏幕 2`…），支持并排对比与单屏放大聚焦。
- **跟手的时间轴体验**：拖动时间轴秒出缩略图、停手后自动加载高清原图，支持倍速回放与按应用分段跳转。

---

## 核心特性

### 1. 隐私分级直观可调 · AI 助手 4 步接入

<div align="center">
  <img src="docs/assets/preview-privacy-ai.png" alt="可视化四档隐私控制与 AI 助手接入预览" width="100%" />
</div>

- **四档可视化采集规则**：在「设置 → 隐私与存储 → 应用记录规则」中可直接下拉调整 **普通应用、聊天应用（微信/QQ/飞书/钉钉/Telegram/Discord/Slack 等）、密码管理器、隐私浏览与银行/支付窗口** 的记录档位（`不记录` / `只记在用` / `记标题` / `记内容`），改动即时热生效，并支持单应用精细覆盖与本机加密个人敏感词脱敏。
- **精细化只读 MCP 授权**：支持按助手独立签发与吊销通信密码、持久记录访问审计日志，自由选择读取范围（仅概览 / 概览与标题 / 文字摘录 / 可选完全开放与 `get_image` 截图直读）与可查时间窗口（1 小时至 365 天）。

### 2. 全离线中文 OCR 与毫秒级全文检索

- **开箱即用，无需装 Python**：发行版内置独立 Python 3.12 运行时与 RapidOCR（PP-OCRv6 中文离线模型），不联网即可完成中英文识别；同时提供 **CPU 通用版** 与 **NVIDIA CUDA 加速版**。
- **SQLite WAL + FTS5 全文检索**：结合 Windows UIA 辅助文本提取与感知差异去重，支持按关键词、应用名、时间范围毫秒级定位记录；存储空间统计改用无锁 SQL 汇总，秒开不卡顿。

### 3. 游戏模式零残留休眠 & 本地加密留存

- **打游戏彻底释放内存与显存**：将 OCR 隔离至按需启动的独立子进程；检测到游戏进程（如 CS2 等）或手动暂停时自动退出 OCR 子进程，100% 释放内存（约 1 GB+）与 NVIDIA CUDA 显存占用，退出游戏后按需自动恢复。
- **本地 AES-GCM 加密与滚动清理**：原图经本机 AES-GCM 加密保存，默认滚动保留最近 **7 天** 且总上限 **10 GB**，超期自动清理原图，同时完整保留 OCR 文字与全文搜索索引。

---

## 下载与安装

支持 **Windows 10 / 11（64 位）**，全部运行环境与离线中文 OCR 模型均已内置，**无需安装 Python，无需联网下载模型**：

| 版本 | 适用人群 | Windows 安装程序（推荐） | 便携版 ZIP（免安装） |
| :--- | :--- | :--- | :--- |
| **CPU 通用版（默认推荐）** | 所有 Windows 10/11 电脑，体积轻巧 | [**`Shiguang-v0.2.0-win64-cpu-Setup.exe`**](https://github.com/Y-J-C/shiguang/releases/download/v0.2.0/Shiguang-v0.2.0-win64-cpu-Setup.exe)（95 MB） | [**`cpu-portable.zip`**](https://github.com/Y-J-C/shiguang/releases/download/v0.2.0/Shiguang-v0.2.0-win64-cpu-portable.zip)（128 MB） |
| **NVIDIA CUDA 加速版** | NVIDIA 独立显卡用户，OCR 更快（无支持显卡自动回退 CPU） | [**`Shiguang-v0.2.0-win64-cuda-Setup.exe`**](https://github.com/Y-J-C/shiguang/releases/download/v0.2.0/Shiguang-v0.2.0-win64-cuda-Setup.exe)（1.15 GB） | [**`cuda-portable.zip`**](https://github.com/Y-J-C/shiguang/releases/download/v0.2.0/Shiguang-v0.2.0-win64-cuda-portable.zip)（1.60 GB） |

> 完整校验文件见 [**`SHA256SUMS.txt`**](https://github.com/Y-J-C/shiguang/releases/download/v0.2.0/SHA256SUMS.txt) · 全部历史版本见 [**Releases 页面**](https://github.com/Y-J-C/shiguang/releases)。

<details>
<summary><strong>首次运行、SmartScreen 提示与升级说明（点击展开）</strong></summary>

- **Windows SmartScreen 提示**：开源发行版暂未购置商业代码签名证书。首次运行安装程序若出现蓝色安全提示，点击 **「更多信息 → 仍要运行」** 即可。
- **直接覆盖升级不丢数据**：从旧版本直接运行新版安装程序即可覆盖更新，原有记录、设置与助手授权都会完整保留。
- **个人数据位置**：默认保存在 `%LOCALAPPDATA%\Shiguang\data`，可在「设置 → 隐私与存储」随时迁移到其他盘符；卸载程序不会删除你的历史记录。

</details>

---

## 10 秒接入你的 AI 助手

1. 打开拾光桌面端，进入 **「设置 → AI 助手」**；
2. 点击 **「01 复制安装提示词」**，发给你常用的 AI 助手（Codex、Claude、Cursor、OpenClaw、Muse 等），或手动加载本仓库 [`skill/`](skill/README.md) 目录；
3. 点击底部 **「开启接入」**（同一 Wi-Fi 下其他设备可按需打开「允许局域网访问」），把连接地址与通信密码填入 AI 助手的安全凭据区；
4. 选定只读读取范围后，直接提问即可：

| 配套中文角色 | 擅长场景 | 你可以这样问 |
| :--- | :--- | :--- |
| **报错侦探** | 跨 IDE / 终端 / 浏览器还原排障路径 | *“用报错侦探帮我理一下刚才终端那个报错是怎么来的”* |
| **承诺管家** | 追踪还没闭环的事项与待办 | *“用承诺管家看看今天有哪些打开过但还没收尾的事”* |
| **专注教练** | 复盘注意力分布与切屏分心时段 | *“用专注教练帮我分析一下今天下午的专注节奏”* |
| **日报主编** | 按真实时间线整理有据可查的工作日报/周报 | *“用日报主编帮我整理今天的开发进展”* |
| **决策复盘师** | 回顾技术选型与方案权衡过程 | *“用决策复盘师复盘我刚才对比这几个方案的过程”* |
| **生活编剧** | 温和回顾今天的工作、学习与休息节奏 | *“用生活编剧带我回顾一下今天是怎么度过的”* |

> 跨网络/公网访问请自行通过 Tailscale、反向代理或可信隧道转发本机回环地址，拾光默认只监听本机回环与可选局域网私有地址，不主动暴露公网。详见 [远端连接参考](docs/guides/remote-connections.md) 与 [`skill/README.md`](skill/README.md)。

---

## 本地优先架构

<div align="center">
  <img src="docs/assets/architecture.png" alt="拾光本地优先分层架构图" width="100%" />
</div>

拾光采用 **Tauri 2（Rust）+ React 19 + Python 本地引擎** 分层架构：桌面壳与前端通过私密回环 HTTP + 随机令牌与本地 Python 引擎通信，采集、加密存储、独立子进程 OCR 与只读 MCP 彼此解耦。

```text
shiguang/
├── apps/
│   ├── desktop-ui/          # React 19 + TypeScript + Vite 桌面工作台（时间线 / 搜索 / 设置）
│   └── desktop-tauri/       # Tauri 2 (Rust) 原生壳、托盘、开机自启、引擎守护与 MCP Bridge
├── engine/                  # Python 本地核心引擎（采集 / UIA / 独立子进程 RapidOCR / SQLite FTS5 / 只读 MCP）
├── skill/                   # 配套 AI 助手 Skill 包与 6 个中文桌面角色库
├── packaging/windows/       # Windows 64 位独立发行版打包脚本与 Inno Setup 配置
└── docs/                    # 架构说明、存储契约、本地 API 与只读 MCP 规范
```

详细文档：[系统架构](docs/architecture.md) · [存储结构](docs/contracts/storage-schema.md) · [本地 HTTP API](docs/contracts/local-api.md) · [只读 MCP 规范](docs/contracts/read-only-mcp.md) · [远端连接参考](docs/guides/remote-connections.md)

---

<details>
<summary><strong>常见问题 FAQ（点击展开）</strong></summary>

- **拾光会上传我的屏幕截图吗？**
  不会。截图经本机 AES-GCM 加密存储在本地硬盘，OCR 识别和全文检索全部离线完成。只有当你手动开启 AI 助手接入并授予相应权限后，AI 才能通过你的通信密码读取授权范围内的内容。
- **长期后台运行会不会把硬盘占满？**
  不会。默认原图滚动保留 **7 天**、总容量上限 **10 GB**（均可在「设置 → 隐私与存储」自由调整），超期或超限自动从最旧原图开始清理，同时保留占用极小的文字检索索引。
- **玩游戏会掉帧或被反作弊拦截吗？**
  拾光内置游戏模式，检测到游戏进程会自动暂停采集并终止独立 OCR 子进程，彻底释放内存与 GPU 显存，不注入任何游戏进程。
- **微信、QQ、密码管理器或银行页面会被记录吗？**
  默认规则下，密码管理器与含「无痕/密码/验证码/银行/支付」标题的窗口会自动跳过不记录；微信、QQ、飞书、Telegram 等聊天软件默认仅记录在用时长，不截屏不识别。所有分类和单应用规则均可在「设置 → 隐私与存储 → 应用记录规则」里随时调整。

</details>

<details>
<summary><strong>本地开发与自行打包（点击展开）</strong></summary>

环境要求：**Python 3.11+**、**Node.js 24 LTS**、**Rust（stable）**。以 Windows PowerShell 为例：

```powershell
# 1. Python 本地引擎测试与自检
cd engine
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[test]"
.\.venv\Scripts\python -m pytest
.\.venv\Scripts\python -m shiguang_engine --self-check

# 2. 前端工作台测试与构建
cd ..\apps\desktop-ui
npm ci
npm test
npm run typecheck
npm run build

# 3. Rust 桌面壳测试与构建
cd ..\desktop-tauri
cargo test
cargo build --release --bins

# 4. 自行打包 Windows 安装程序与便携版（需 uv 与 Inno Setup）
cd ..\..
.\packaging\windows\build-release.ps1 -Version 0.2.0
```

</details>

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。如果拾光对你有帮助，欢迎点一颗 ⭐ Star 或通过 [Issues](https://github.com/Y-J-C/shiguang/issues) 反馈建议。

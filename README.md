<div align="center">

<img src="apps/desktop-ui/src/assets/shiguang-logo.png" alt="拾光 Shiguang" width="88" />

# 拾光 Shiguang

**本地优先的个人桌面记忆与 AI 上下文助手**

在你的电脑本地静默记录屏幕活动、离线完成中文 OCR 与全文检索，并通过标准只读 MCP 让你的个人 AI 助手真正读懂你正在做什么——**数据全部留在本机，零云端强制绑定。**

[![Release](https://img.shields.io/github/v/release/Y-J-C/shiguang?label=%E6%9C%80%E6%96%B0%E5%8F%91%E8%A1%8C%E7%89%88&color=2563eb)](https://github.com/Y-J-C/shiguang/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-0ea5e9)](#下载与安装)
[![Protocol](https://img.shields.io/badge/MCP-Read--Only%20Standard-10b981)](#10-秒接入你的-ai-助手)
[![License](https://img.shields.io/badge/License-MIT-6366f1)](LICENSE)

[**立即下载安装（v0.2.0）**](https://github.com/Y-J-C/shiguang/releases/latest) · [**接入 AI 助手（Skill）**](skill/README.md) · [**架构与技术文档**](docs/architecture.md)

</div>

---

## 为什么做拾光？

日常用电脑时，我们总在不停切换 IDE、终端、浏览器、文档与聊天窗口：

- **“刚才看过的那个报错 / 网页 / 代码片段在哪来着？”** —— 忘了在哪个标签页看过，打开拾光输入关键词，毫秒级搜出当时的画面与文字，或者直接拖动时间线回到那一刻。
- **“帮我接着刚才的事继续做，顺便整理一下今天干了什么”** —— 不用反复复制粘贴背景给 AI，把拾光接入你的 Codex、Claude、Cursor、OpenClaw 等个人助手，它就能在你的只读授权下直接读取近期桌面上下文。
- **“我想要桌面记忆，但绝不想把屏幕截图上传到别人的服务器”** —— 拾光把截图加密、离线中文识别和全文检索全部做在本机，没有任何强制云服务或账号体系。

---

## 核心特性

### 1. 多屏物理顺序回放时间线
- **所见即所得的多屏视图**：自动按 Windows 物理从左到右排列与编号（`屏幕 1`、`屏幕 2`…），支持并排回放与单屏放大聚焦。
- **丝滑跟手的拖动体验**：拖动时间轴时先秒出缩略图、停手后自动加载高清原图，支持多倍速回放与按应用分段跳转。

### 2. 全离线中文 OCR 与毫秒级全文检索
- **开箱即用的离线识别**：发行版内置独立 Python 运行时与 RapidOCR（PP-OCRv6 中文模型），不装 Python、不联网下载模型即可运行；同时提供 **CPU 通用版** 与 **NVIDIA CUDA 加速版**。
- **SQLite FTS5 全文检索**：支持按关键词、应用名、时间范围快速定位历史记录，结合 Windows UIA 辅助提取，减少冗余识别开销。

### 3. 极简 4 步接入任意 AI 助手 + 中文角色库
- **标准只读 MCP 协议**：仅暴露只读桌面取证工具，支持本机回环（`127.0.0.1`）与可选局域网双监听；支持按助手独立配置通信密码、读取范围（仅概览 / 含标题 / 含脱敏文字 / 可选完全开放与截图直读 `get_image`）与时间窗。
- **配套开源 Skill 与 6 个中文角色**：见 [`skill/README.md`](skill/README.md)，支持把一句话提示词发给 AI 自动完成配置，并内置 **报错侦探、承诺管家、专注教练、日报主编、决策复盘师、生活编剧** 6 个可自定义角色。

### 4. 默认克制的隐私与性能设计
- **本地加密与滚动清理**：截图采用本地 AES-GCM 加密存储，默认滚动保留最近 **7 天** 且总上限 **10 GB**，到期自动清理原图同时完整保留文字检索索引；存储空间统计毫秒级秒开。
- **可视化分级隐私防线**：支持在「设置 → 隐私与存储」直接下拉调整普通应用、聊天应用（微信/QQ/飞书等）、密码管理器及隐私/支付窗口的记录档位，支持单应用覆盖、个人敏感词脱敏与完整访问审计日志。
- **打游戏自动休眠 & 零残留释放**：检测到游戏进程或手动暂停时自动终止独立 OCR 子进程，100% 释放内存与 NVIDIA CUDA 显存，退出后按需唤醒；日常后台轻盈安静。

---

## 下载与安装

支持 **Windows 10 / 11（64 位）**，已内置全部运行环境与离线中文 OCR 模型，无需安装 Python：

- **默认推荐**：直接下载 [**Windows 安装程序（CPU 通用版）**](https://github.com/Y-J-C/shiguang/releases/download/v0.2.0/Shiguang-v0.2.0-win64-cpu-Setup.exe)，适用于所有 Windows 电脑，双击下一步即可完成安装。
- **NVIDIA 显卡加速版**：如果你使用 NVIDIA 独立显卡、希望 OCR 识别更快，可选 [**CUDA 安装程序（显卡加速版）**](https://github.com/Y-J-C/shiguang/releases/download/v0.2.0/Shiguang-v0.2.0-win64-cuda-Setup.exe)（不支持时会自动回退 CPU）。
- **便携版（ZIP）**：如偏好免安装、解压即用，可在 [**Releases 页面**](https://github.com/Y-J-C/shiguang/releases/latest) 获取对应的 `.zip` 便携版与 `SHA256SUMS.txt` 校验文件。

> **首次运行提示**
> - **SmartScreen 拦截**：开源发行版暂未购置商业代码签名证书，首次运行若弹出 Windows 安全提示，点击 **「更多信息 → 仍要运行」** 即可。
> - **数据独立保存**：个人记录默认保存在 `%LOCALAPPDATA%\Shiguang\data`（可在「设置 → 常规」自由迁移），覆盖升级或卸载均不会删除历史记录。

---

## 10 秒接入你的 AI 助手

1. 打开拾光桌面端，进入 **「设置 → AI 助手」**；
2. 点击 **「01 复制安装提示词」**，直接发给你的 Codex / Claude / Cursor / OpenClaw 等助手（或手动加载本仓库 [`skill/`](skill/README.md) 目录）；
3. 点击底部 **「开启接入」**，按需打开「允许局域网访问」，复制连接地址与通信密码填入你的 AI 助手安全凭据区；
4. 选定只读读取范围后，直接问 AI：*“我刚才在干嘛？”*、*“用报错侦探帮我理一下刚才的问题”* 或 *“用日报主编总结今天的工作”*。

> 跨网络/公网访问由用户自行通过 Tailscale、反向代理或可信隧道转发本机地址，拾光默认只监听本机回环和当前局域网私有地址，不主动暴露公网。

---

## 技术架构与仓库结构

拾光采用 **Tauri（Rust）+ React + Python 本地引擎** 分层架构：前端与原生壳通过私密回环 HTTP + 随机令牌与本地 Python 引擎通信，采集、加密存储、OCR 与只读 MCP 服务各自解耦。

```text
shiguang/
├── apps/
│   ├── desktop-ui/          # React 19 + TypeScript + Vite 桌面工作台（时间线 / 搜索 / 设置）
│   └── desktop-tauri/       # Tauri 2 (Rust) 原生壳、托盘、开机自启、引擎守护与 MCP Bridge
├── engine/                  # Python 本地核心引擎（采集 / UIA / RapidOCR / SQLite WAL+FTS5 / 只读 MCP）
├── skill/                   # 配套 AI 助手 Skill 包与 6 个中文桌面角色库
├── packaging/windows/       # Windows 64 位独立发行版打包脚本与 Inno Setup 配置
└── docs/                    # 架构说明、存储契约、本地 API 与只读 MCP 规范
```

详细技术文档：
- [系统架构](docs/architecture.md) · [存储结构](docs/contracts/storage-schema.md) · [本地 HTTP API](docs/contracts/local-api.md) · [只读 MCP 规范](docs/contracts/read-only-mcp.md) · [远端连接参考](docs/guides/remote-connections.md)

---

## 本地开发与自行打包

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
```

### 自行构建 Windows 发行版

本仓库内置了完整的独立发行版打包脚本（需安装 `uv` 与 Inno Setup 6/7）：

```powershell
# 构建通用 CPU 版（安装程序 + 便携版 + 隔离冒烟测试 + SHA256SUMS）
.\packaging\windows\build-release.ps1 -Version 0.1.0 -Variants cpu

# 同时构建 CPU 版与 NVIDIA CUDA 加速版
.\packaging\windows\build-release.ps1 -Version 0.1.0 -Variants cpu,cuda
```

> 开发者可通过环境变量 `SHIGUANG_PYTHON` 指定自定义 Python 解释器、`PYTHONTZPATH` 指定时区数据目录、`SHIGUANG_DATA_DIR` 指定隔离测试数据目录；正式发行版内置 `runtime/` 目录，启动时会自动发现并隔离宿主机 Python 环境。

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。

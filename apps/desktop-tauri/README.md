# 拾光 Windows 桌面壳

需要 Rust stable MSVC、Visual Studio C++ Build Tools、Windows SDK、WebView2、Python 3.11+ 和 Node.js。先安装本地引擎及前端依赖，再从本目录构建。

```powershell
python -m pip install -e ../../engine
npm --prefix ../desktop-ui ci
npm --prefix ../desktop-ui run build
cargo build --locked
.\target\debug\shiguang-desktop.exe
```

桌面壳默认从 PATH 启动 `python`，数据目录为 `%LOCALAPPDATA%\Shiguang\data`。可用 `SHIGUANG_PYTHON` 和 `SHIGUANG_DATA_DIR` 覆盖。托管引擎以离线模式启动，未启用真实屏幕采集。关闭窗口会隐藏至托盘。选择「退出拾光」会请求停止并等待引擎退出。

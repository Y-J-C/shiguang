[CmdletBinding()]
param(
    [string]$Version = "0.2.0",
    [ValidateSet("cpu", "cuda")]
    [string[]]$Variants = @("cpu", "cuda"),
    [string]$OutputDir = "",
    [string]$WorkDir = "",
    [string]$ModelsDir = "",
    [string]$CudaWheelCache = "",
    [string]$IsccPath = "",
    [switch]$SkipBuildBinaries,
    [switch]$SkipSmokeTest
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $OutputDir) {
    $OutputDir = Join-Path $RepoRoot "dist-release\v$Version"
}
if (-not $WorkDir) {
    $WorkDir = Join-Path $RepoRoot "dist-release\_work-v$Version"
}

function Resolve-Tool([string]$Explicit, [string[]]$Candidates, [string]$Label) {
    if ($Explicit) {
        if (-not (Test-Path $Explicit)) { throw "$Label not found at: $Explicit" }
        return (Resolve-Path $Explicit).Path
    }
    foreach ($candidate in $Candidates) {
        if ($candidate -and (Test-Path $candidate)) {
            return (Resolve-Path $candidate).Path
        }
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    throw "Unable to locate $Label. Pass the path explicitly."
}

function Resolve-ModelsDir([string]$Explicit) {
    $candidates = @(
        $Explicit,
        $env:SHIGUANG_OCR_MODELS_DIR,
        "E:\PersonalContextAgent\output\installer-build-68-01\env\Lib\site-packages\rapidocr\models",
        (Join-Path $RepoRoot ".venv\Lib\site-packages\rapidocr\models")
    ) | Where-Object { $_ }
    $required = @(
        "PP-OCRv6_det_small.onnx",
        "PP-OCRv6_rec_small.onnx",
        "ch_ppocr_mobile_v2.0_cls_mobile.onnx"
    )
    foreach ($dir in $candidates) {
        if ((Test-Path $dir) -and ($required | ForEach-Object { Test-Path (Join-Path $dir $_) }) -notcontains $false) {
            return (Resolve-Path $dir).Path
        }
    }
    throw "Preinstalled RapidOCR PP-OCRv6 models not found. Provide -ModelsDir containing: $($required -join ', ')"
}

function Copy-WithUtf8Bom([string]$SourcePath, [string]$DestPath) {
    $content = [System.IO.File]::ReadAllText($SourcePath, [System.Text.Encoding]::UTF8)
    $utf8Bom = New-Object System.Text.UTF8Encoding($true)
    [System.IO.File]::WriteAllText($DestPath, $content, $utf8Bom)
}

function Invoke-Checked([string]$Exe, [string[]]$Arguments, [string]$Cwd = "") {
    if ($Cwd) { Push-Location $Cwd }
    try {
        & $Exe @Arguments
        if ($LASTEXITCODE -ne 0) {
            throw "Command failed with exit code ${LASTEXITCODE}: $Exe $($Arguments -join ' ')"
        }
    } finally {
        if ($Cwd) { Pop-Location }
    }
}

function Ensure-ManagedPython312([string]$UvExe) {
    Write-Host "=== Ensuring standalone relocatable Python 3.12 via uv ==="
    Invoke-Checked $UvExe @("python", "install", "3.12", "--managed-python")
    $pyExe = (& $UvExe python find 3.12 --managed-python).Trim()
    if (-not $pyExe -or -not (Test-Path $pyExe)) {
        throw "uv failed to locate managed standalone Python 3.12"
    }
    $pyRoot = Split-Path -Parent $pyExe
    if (-not (Test-Path (Join-Path $pyRoot "Lib"))) {
        throw "Unexpected standalone Python layout at $pyRoot (missing Lib/)"
    }
    return $pyRoot
}

function Trim-Runtime([string]$RuntimeDir) {
    $removeDirs = @(
        "tcl", "include", "libs", "Doc", "Tools", "Scripts",
        "Lib\test", "Lib\tkinter", "Lib\idlelib", "Lib\ensurepip",
        "Lib\turtledemo", "Lib\pydoc_data", "Lib\venv", "Lib\lib2to3",
        "Lib\unittest", "Lib\distutils"
    )
    foreach ($rel in $removeDirs) {
        $target = Join-Path $RuntimeDir $rel
        if (Test-Path $target) {
            Remove-Item -Path $target -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    Get-ChildItem -Path $RuntimeDir -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    Get-ChildItem -Path $RuntimeDir -Recurse -File -Include "*.pdb", "*.lib", "*.a" -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue
    # Strip unused tcl/tk DLLs if present
    Get-ChildItem -Path (Join-Path $RuntimeDir "DLLs") -File -Include "tcl*.dll", "tk*.dll", "_tkinter.pyd" -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue
}

function Ensure-VcRuntimeDlls([string]$RuntimeDir) {
    $sys32 = Join-Path $env:SystemRoot "System32"
    foreach ($dll in @("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll")) {
        $dest = Join-Path $RuntimeDir $dll
        if (-not (Test-Path $dest)) {
            $src = Join-Path $sys32 $dll
            if (Test-Path $src) {
                Copy-Item -Path $src -Destination $dest -Force
            }
        }
    }
}

function Write-ReleaseReadme([string]$StageDir, [string]$Version, [string]$Variant) {
    $variantDesc = if ($Variant -eq "cuda") {
        "NVIDIA CUDA 12 GPU 加速版（无支持 GPU 时自动回退 CPU）"
    } else {
        "通用 CPU 版（兼容所有 Windows 10/11 64 位电脑）"
    }
    $text = @"
拾光 Shiguang v$Version ($variantDesc)
================================================================

使用说明：
1. 双击 shiguang-desktop.exe 启动拾光（首次运行若弹出 Windows Defender SmartScreen，点击「更多信息 -> 仍要运行」即可）。
2. 所有运行依赖（独立 Python、本地引擎、RapidOCR 与 PP-OCRv6 中文离线模型）已全部内置，无需安装 Python 或下载模型。
3. 个人记录默认保存在 %LOCALAPPDATA%\Shiguang\data（可在「设置 -> 常规」随时修改），卸载程序不会删除你的历史记录。
4. 如需让 Codex / Claude / Cursor / OpenClaw 等 AI 助手接入，请打开「设置 -> AI 助手」按页面 4 步指引操作。

项目主页与问题反馈：
https://github.com/Y-J-C/shiguang
"@
    $utf8Bom = New-Object System.Text.UTF8Encoding($true)
    [System.IO.File]::WriteAllText((Join-Path $StageDir "README.txt"), $text, $utf8Bom)
}

function Test-StagedRelease([string]$StageDir, [string]$Variant) {
    Write-Host "=== Clean-room smoke testing staged $Variant release ==="
    $runtimePy = Join-Path $StageDir "runtime\python.exe"
    $tempData = Join-Path $WorkDir "smoke-data-$Variant"
    if (Test-Path $tempData) { Remove-Item -Path $tempData -Recurse -Force }
    New-Item -ItemType Directory -Path $tempData -Force | Out-Null

    $smokeScript = @"
import json, os, subprocess, sys, time, urllib.request
from pathlib import Path
from PIL import Image, ImageDraw
import shiguang_engine, rapidocr, zoneinfo
from shiguang_engine.capture.ocr_worker import RapidOCREngine

stage = Path(sys.argv[1]).resolve()
data_dir = Path(sys.argv[2]).resolve()
variant = sys.argv[3]

# 1. Verify strict isolation: engine & rapidocr live inside staged runtime
eng_path = Path(shiguang_engine.__file__).resolve()
ocr_path = Path(rapidocr.__file__).resolve()
assert stage in eng_path.parents, f'Engine leaked outside stage: {eng_path}'
assert stage in ocr_path.parents, f'RapidOCR leaked outside stage: {ocr_path}'

# 2. Verify tzdata works
tz = zoneinfo.ZoneInfo('Asia/Shanghai')
assert str(tz) == 'Asia/Shanghai'

# 3. Verify offline RapidOCR inference on synthetic image
img = Image.new('RGB', (480, 120), 'white')
draw = ImageDraw.Draw(img)
draw.text((24, 36), 'SHIGUANG RELEASE SMOKE 2026', fill='black')
ocr = RapidOCREngine(preference='cpu' if variant == 'cpu' else 'auto')
result = ocr.recognize(img)
print('OCR backend:', ocr.backend, 'provider:', ocr.provider, 'fallback:', ocr.fallback_reason, 'text:', repr(result.get('text', '')))
assert 'text' in result

# 4. Verify managed engine startup + /v1/health handshake
env = {k: v for k, v in os.environ.items() if k.upper() not in ('PYTHONPATH', 'SHIGUANG_PYTHON')}
env['PYTHONNOUSERSITE'] = '1'
env['PYTHONUTF8'] = '1'
env['PYTHONTZPATH'] = str(stage / 'runtime' / 'Lib' / 'site-packages' / 'tzdata' / 'zoneinfo')
proc = subprocess.Popen(
    [sys.executable, '-B', '-m', 'shiguang_engine', 'serve', '--managed', '--data-dir', str(data_dir)],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
)
try:
    line = proc.stdout.readline().decode('utf-8').strip()
    assert line, f'No handshake line; stderr={proc.stderr.read().decode("utf-8", "replace")}'
    hs = json.loads(line)
    req = urllib.request.Request(hs['url'] + '/v1/health', headers={'Authorization': 'Bearer ' + hs['token']})
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200
        body = json.loads(resp.read().decode('utf-8'))
        print('Managed engine health:', body)
        assert body.get('status') == 'ready'
finally:
    if proc.stdin:
        proc.stdin.close()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
print('CLEAN-ROOM SMOKE PASSED FOR', variant)
"@

    $savedPyPath = $env:PYTHONPATH
    $savedSgPy = $env:SHIGUANG_PYTHON
    $savedTz = $env:PYTHONTZPATH
    $savedNoUser = $env:PYTHONNOUSERSITE
    try {
        Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
        Remove-Item Env:SHIGUANG_PYTHON -ErrorAction SilentlyContinue
        $env:PYTHONTZPATH = Join-Path $StageDir "runtime\Lib\site-packages\tzdata\zoneinfo"
        $env:PYTHONNOUSERSITE = "1"
        Invoke-Checked $runtimePy @("-B", "-c", $smokeScript, $StageDir, $tempData, $Variant)
    } finally {
        if ($null -ne $savedPyPath) { $env:PYTHONPATH = $savedPyPath } else { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue }
        if ($null -ne $savedSgPy) { $env:SHIGUANG_PYTHON = $savedSgPy } else { Remove-Item Env:SHIGUANG_PYTHON -ErrorAction SilentlyContinue }
        if ($null -ne $savedTz) { $env:PYTHONTZPATH = $savedTz } else { Remove-Item Env:PYTHONTZPATH -ErrorAction SilentlyContinue }
        if ($null -ne $savedNoUser) { $env:PYTHONNOUSERSITE = $savedNoUser } else { Remove-Item Env:PYTHONNOUSERSITE -ErrorAction SilentlyContinue }
        Remove-Item -Path $tempData -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$uvExe = Resolve-Tool "" @("uv", "$env:LOCALAPPDATA\hermes\bin\uv.exe") "uv"
$isccExe = Resolve-Tool $IsccPath @(
    "iscc",
    "E:\PersonalContextAgent\output\installer-build-68-01\tools\inno-7.1.1-x64\installed\ISCC.exe",
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
) "Inno Setup (ISCC.exe)"
$resolvedModels = Resolve-ModelsDir $ModelsDir
if (-not $CudaWheelCache) {
    $defaultCache = "E:\PersonalContextAgent\output\installer-build-68-01\cache"
    if (Test-Path $defaultCache) { $CudaWheelCache = $defaultCache }
}

New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
New-Item -ItemType Directory -Path $WorkDir -Force | Out-Null

# 1. Build frontend & Rust release binaries
$desktopExe = Join-Path $RepoRoot "apps\desktop-tauri\target\release\shiguang-desktop.exe"
$bridgeExe = Join-Path $RepoRoot "apps\desktop-tauri\target\release\shiguang-mcp-bridge.exe"
if (-not $SkipBuildBinaries) {
    Write-Host "=== Building desktop-ui (Vite production bundle) ==="
    Invoke-Checked "npm" @("run", "build") (Join-Path $RepoRoot "apps\desktop-ui")

    Write-Host "=== Building desktop-tauri release binaries ==="
    $buildRs = Join-Path $RepoRoot "apps\desktop-tauri\build.rs"
    if (Test-Path $buildRs) { (Get-Item $buildRs).LastWriteTime = Get-Date }
    Invoke-Checked "cargo" @("build", "--release", "--bins") (Join-Path $RepoRoot "apps\desktop-tauri")
}
if (-not (Test-Path $desktopExe)) { throw "Missing $desktopExe" }
if (-not (Test-Path $bridgeExe)) { throw "Missing $bridgeExe" }

# 2. Ensure standalone Python 3.12
$standalonePyRoot = Ensure-ManagedPython312 $uvExe
Write-Host "Using standalone Python 3.12 from: $standalonePyRoot"

# Prepare UTF-8 BOM copy of shiguang.iss for Inno Setup 7
$issBomPath = Join-Path $WorkDir "shiguang.bom.iss"
Copy-WithUtf8Bom (Join-Path $PSScriptRoot "shiguang.iss") $issBomPath

$producedFiles = @()

foreach ($variant in $Variants) {
    Write-Host "`n============================================================"
    Write-Host "Building Shiguang v$Version ($variant)"
    Write-Host "============================================================"
    $stageDir = Join-Path $WorkDir "stage-$variant"
    if (Test-Path $stageDir) { Remove-Item -Path $stageDir -Recurse -Force }
    New-Item -ItemType Directory -Path $stageDir -Force | Out-Null

    # Copy binaries and release README
    Copy-Item -Path $desktopExe -Destination (Join-Path $stageDir "shiguang-desktop.exe") -Force
    Copy-Item -Path $bridgeExe -Destination (Join-Path $stageDir "shiguang-mcp-bridge.exe") -Force
    Write-ReleaseReadme $stageDir $Version $variant

    # Copy standalone Python into runtime/
    $runtimeDir = Join-Path $stageDir "runtime"
    Copy-Item -Path $standalonePyRoot -Destination $runtimeDir -Recurse -Force
    Get-ChildItem -Path $runtimeDir -Recurse -File -Filter "EXTERNALLY-MANAGED" -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue
    $runtimePy = Join-Path $runtimeDir "python.exe"

    # Install shiguang_engine + runtime packages directly into standalone runtime
    $pipArgs = @(
        "pip", "install",
        "--python", $runtimePy,
        "--break-system-packages",
        "--no-compile"
    )
    if ($variant -eq "cuda" -and $CudaWheelCache -and (Test-Path $CudaWheelCache)) {
        $pipArgs += @("--find-links", $CudaWheelCache)
    }
    $pipArgs += @(
        (Join-Path $RepoRoot "engine"),
        "Pillow>=11,<14",
        "tzdata>=2024.1",
        "rapidocr>=3.0,<4.0"
    )
    if ($variant -eq "cpu") {
        $pipArgs += @("onnxruntime>=1.20,<2.0")
    } else {
        $pipArgs += @(
            "onnxruntime-gpu==1.23.2",
            "nvidia-cuda-runtime-cu12==12.6.77",
            "nvidia-cublas-cu12==12.6.4.1",
            "nvidia-cudnn-cu12==9.10.2.21",
            "nvidia-cufft-cu12==11.3.0.4",
            "nvidia-nvjitlink-cu12==12.6.85"
        )
    }
    Invoke-Checked $uvExe $pipArgs

    # Copy preinstalled PP-OCRv6 models into rapidocr/models
    $modelsDest = Join-Path $runtimeDir "Lib\site-packages\rapidocr\models"
    New-Item -ItemType Directory -Path $modelsDest -Force | Out-Null
    foreach ($modelFile in @("PP-OCRv6_det_small.onnx", "PP-OCRv6_rec_small.onnx", "ch_ppocr_mobile_v2.0_cls_mobile.onnx")) {
        Copy-Item -Path (Join-Path $resolvedModels $modelFile) -Destination (Join-Path $modelsDest $modelFile) -Force
    }

    # Trim bloat & ensure VC++ runtime DLLs
    Trim-Runtime $runtimeDir
    Ensure-VcRuntimeDlls $runtimeDir

    if (-not $SkipSmokeTest) {
        Test-StagedRelease $stageDir $variant
    }

    # Create portable ZIP (tar.exe -a -cf handles >2GB and is fast on Windows 10/11)
    $zipName = "Shiguang-v$Version-win64-$variant-portable.zip"
    $zipPath = Join-Path $OutputDir $zipName
    if (Test-Path $zipPath) { Remove-Item -Path $zipPath -Force }
    $portableWrap = Join-Path $WorkDir "portable-$variant"
    if (Test-Path $portableWrap) { Remove-Item -Path $portableWrap -Recurse -Force }
    $innerDir = Join-Path $portableWrap "Shiguang-v$Version-$variant"
    New-Item -ItemType Directory -Path $portableWrap -Force | Out-Null
    Copy-Item -Path $stageDir -Destination $innerDir -Recurse -Force
    Write-Host "=== Packaging portable archive: $zipName ==="
    Invoke-Checked "tar.exe" @("-a", "-cf", $zipPath, "-C", $portableWrap, "Shiguang-v$Version-$variant")
    Remove-Item -Path $portableWrap -Recurse -Force -ErrorAction SilentlyContinue
    $producedFiles += $zipPath

    # Create Inno Setup installer EXE
    $setupBase = "Shiguang-v$Version-win64-$variant-Setup"
    $variantLabel = if ($variant -eq "cuda") { "NVIDIA CUDA 加速版" } else { "通用 CPU 版" }
    Write-Host "=== Compiling Inno Setup installer: $setupBase.exe ==="
    $iconFile = Join-Path $RepoRoot "apps\desktop-tauri\icons\icon.ico"
    Invoke-Checked $isccExe @(
        "/Q",
        "/DAppVersion=$Version",
        "/DVariant=$variant",
        "/DVariantLabel=$variantLabel",
        "/DStageDir=$stageDir",
        "/DOutputDir=$OutputDir",
        "/DOutputBaseFilename=$setupBase",
        "/DIconFile=$iconFile",
        $issBomPath
    )
    $producedFiles += (Join-Path $OutputDir "$setupBase.exe")
}

# Generate SHA256SUMS.txt
Write-Host "`n=== Generating SHA256SUMS.txt ==="
$shaLines = foreach ($file in $producedFiles) {
    $hash = (Get-FileHash -Path $file -Algorithm SHA256).Hash.ToLowerInvariant()
    $name = Split-Path -Leaf $file
    $mb = [math]::Round((Get-Item $file).Length / 1MB, 2)
    Write-Host ("  {0,-46} {1,8} MB  {2}" -f $name, $mb, $hash.Substring(0, 16) + "...")
    "$hash  $name"
}
$shaPath = Join-Path $OutputDir "SHA256SUMS.txt"
[System.IO.File]::WriteAllLines($shaPath, $shaLines, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "`nRelease artifacts ready in: $OutputDir"

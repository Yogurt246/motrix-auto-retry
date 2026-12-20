<#
    安装 Motrix 自动重试插件 + 本地重试服务。

    默认只复制文件，不启动服务、不设置开机启动：
        powershell -ExecutionPolicy Bypass -File .\install.ps1

    设置登录时自动启动重试服务（谨慎：会自动重试历史失败任务）：
        powershell -ExecutionPolicy Bypass -File .\install.ps1 -Startup

    只查看将写入哪些路径：
        powershell -ExecutionPolicy Bypass -File .\install.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [switch]$Startup,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$motrixData = Join-Path $env:APPDATA "Motrix"
$pluginTarget = Join-Path $motrixData "plugins\local.auto-retry"
$installDir = Join-Path $env:LOCALAPPDATA "MotrixAutoRetry"
$serviceSource = Join-Path $root "retry_service.py"
$pluginSource = Join-Path $root "plugin"

Write-Host "Motrix 数据目录: $motrixData"
Write-Host "插件目标目录: $pluginTarget"
Write-Host "服务安装目录: $installDir"

if (-not (Test-Path -LiteralPath (Join-Path $motrixData "settings.json"))) {
    throw "找不到 $motrixData\settings.json，请先启动一次 Motrix。"
}
if (-not (Test-Path -LiteralPath $serviceSource)) {
    throw "找不到 $serviceSource。"
}
if (-not (Test-Path -LiteralPath (Join-Path $pluginSource "motrix-plugin.json"))) {
    throw "找不到插件 manifest: $pluginSource\motrix-plugin.json。"
}

$manifest = Get-Content -LiteralPath (Join-Path $pluginSource "motrix-plugin.json") -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.id -ne "local.auto-retry") {
    throw "manifest id 不是 local.auto-retry，实际为 $($manifest.id)。"
}

$python = Get-Command py, python -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $python) {
    Write-Warning "没有在 PATH 中找到 Python 3；服务将无法启动。请安装 Python 3.9+ 并勾选 Add to PATH。"
}

if ($DryRun) {
    Write-Host "[DryRun] 将复制插件到 $pluginTarget"
    Write-Host "[DryRun] 将复制服务到 $installDir"
    if ($Startup) { Write-Host "[DryRun] 将创建登录启动快捷方式" }
    return
}

New-Item -ItemType Directory -Path $installDir -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $installDir "data") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $installDir "logs") -Force | Out-Null
Copy-Item -LiteralPath $serviceSource -Destination (Join-Path $installDir "retry_service.py") -Force
Copy-Item -LiteralPath (Join-Path $root "start-retry-service.bat") -Destination (Join-Path $installDir "start-retry-service.bat") -Force
$configTarget = Join-Path $installDir "config.json"
if (-not (Test-Path -LiteralPath $configTarget)) {
    Copy-Item -LiteralPath (Join-Path $root "config.example.json") -Destination $configTarget
    Write-Host "已创建配置文件: $configTarget"
} else {
    Write-Host "保留已有配置文件: $configTarget"
}

if (Test-Path -LiteralPath $pluginTarget) {
    Remove-Item -LiteralPath $pluginTarget -Recurse -Force
}
New-Item -ItemType Directory -Path $pluginTarget -Force | Out-Null
Copy-Item -Path (Join-Path $pluginSource "*") -Destination $pluginTarget -Recurse -Force

Write-Host ""
Write-Host "安装完成。" -ForegroundColor Green
Write-Host "1. 启动重试服务: $installDir\start-retry-service.bat"
Write-Host "   （或运行: python `"$installDir\retry_service.py`" --config `"$configTarget`"）"
Write-Host "2. 完全退出并重新打开 Motrix，插件页应出现“自动重试失败任务”。"
Write-Host "3. 服务默认串行重试，任务间隔 90 秒，失败按 5 分钟起指数退避。"

if ($Startup) {
    $startupDir = [Environment]::GetFolderPath("Startup")
    $shortcutPath = Join-Path $startupDir "MotrixAutoRetry.lnk"
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = Join-Path $installDir "start-retry-service.bat"
    $shortcut.WorkingDirectory = $installDir
    $shortcut.WindowStyle = 7
    $shortcut.Description = "Motrix 失败任务自动重试服务"
    $shortcut.Save()
    Write-Host "已创建登录启动快捷方式: $shortcutPath"
} else {
    Write-Host "未设置开机启动。需要自动启动时重新运行: .\install.ps1 -Startup"
}

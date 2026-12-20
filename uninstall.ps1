[CmdletBinding()]
param(
    [switch]$Purge
)

$ErrorActionPreference = "Stop"
$motrixData = Join-Path $env:APPDATA "Motrix"
$pluginTarget = Join-Path $motrixData "plugins\local.auto-retry"
$installDir = Join-Path $env:LOCALAPPDATA "MotrixAutoRetry"
$shortcutPath = Join-Path ([Environment]::GetFolderPath("Startup")) "MotrixAutoRetry.lnk"

Write-Host "停止重试服务..."
$processes = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -match "retry_service\.py" }
foreach ($process in $processes) {
    try {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop
        Write-Host "已停止 PID $($process.ProcessId)"
    } catch {
        Write-Warning "停止 PID $($process.ProcessId) 失败: $($_.Exception.Message)"
    }
}

if (Test-Path -LiteralPath $pluginTarget) {
    Remove-Item -LiteralPath $pluginTarget -Recurse -Force
    Write-Host "已删除插件: $pluginTarget"
}

if (Test-Path -LiteralPath $shortcutPath) {
    Remove-Item -LiteralPath $shortcutPath -Force
    Write-Host "已删除登录启动快捷方式: $shortcutPath"
}

if ($Purge) {
    if (Test-Path -LiteralPath $installDir) {
        Remove-Item -LiteralPath $installDir -Recurse -Force
        Write-Host "已删除服务目录: $installDir"
    }
} else {
    Write-Host "保留服务目录: $installDir（加 -Purge 可一并删除）"
}

Write-Host "完成。请重启 Motrix 使插件卸载生效。"

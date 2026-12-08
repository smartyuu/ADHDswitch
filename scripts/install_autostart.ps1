<#
    安装 Anchor 开机自启（Windows 计划任务）。

    关键设计：**仅在用户登录时运行**，不勾选「不管用户是否登录都要运行」。

    原因：计划任务若以 SYSTEM 身份或 Session 0 运行，
    就没有交互式桌面，`GetForegroundWindow()` 恒返回 0，
    窗口标题采集会退化到 Z 序启发式 —— **窗口切换事件的精度直接受损**，
    而窗口切换正是 TRL（任务重启延迟）的起点，精度受损等于实验数据作废。

    用法：
        powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
        powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Uninstall
        powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1 -Status
#>

param(
    # 任务名（便于识别与管理）
    [string]$TaskName = 'AnchorDaemon',
    # 监听目录（多个用逗号分隔）
    [string]$WatchPaths = 'E:\yzh_project\adhdswitch',
    # 日志保留天数
    [int]$LogKeepDays = 14,
    [switch]$Uninstall,
    [switch]$Status
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $Python) { $Python = 'C:\Program Files\python\python.exe' }

function Show-Status {
    Write-Host ''
    Write-Host '=== Anchor 自启状态 ===' -ForegroundColor Cyan
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) {
        Write-Host "计划任务 '$TaskName' : 未安装" -ForegroundColor Yellow
    } else {
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host "计划任务 '$TaskName' : 已安装"
        Write-Host "  状态    : $($task.State)"
        Write-Host "  上次运行: $($info.LastRunTime)"
        Write-Host "  下次运行: $($info.NextRunTime)"
        Write-Host "  上次结果: $($info.LastTaskResult)"
    }
    $proc = Get-CimInstance Win32_Process -Filter "Name like '%python%'" |
        Where-Object { $_.CommandLine -match 'anchor.cli daemon' }
    Write-Host "  运行中的 daemon: $(if ($proc) { $proc.ProcessId -join ', ' } else { '无' })"
    $logDir = Join-Path $Root 'logs'
    if (Test-Path $logDir) {
        Write-Host ''
        Write-Host '日志文件:'
        Get-ChildItem $logDir -Filter 'anchor_*.log' -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 5 |
            ForEach-Object { Write-Host "  $($_.Name)  $($_.Length) 字节" }
    }
    Write-Host ''
}

if ($Status) { Show-Status; exit 0 }

if ($Uninstall) {
    Write-Host "移除计划任务 '$TaskName' …"
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host '已移除。' -ForegroundColor Green
    exit 0
}

# --------------------------------------------------------------------------
# 安装
# --------------------------------------------------------------------------
Write-Host "安装 Anchor 开机自启…" -ForegroundColor Cyan
Write-Host "  python : $Python"
Write-Host "  根目录 : $Root"

# 环境变量：出网授权 + 每日预算
$envBlock = @"
set "ANCHOR_ALLOW_UPLOAD=1"
set "ANCHOR_DAILY_BUDGET=12"
set "PYTHONUNBUFFERED=1"
"@

# 启动命令：先 cd 到根目录，再跑 daemon
$watchArgs = ($WatchPaths -split ',' | ForEach-Object { '"' + $_.Trim() + '"' }) -join ' '
$arguments = "-m anchor.cli daemon --watch $watchArgs"
$projectRoot = $Root

$action = New-ScheduledTaskAction -Execute $Python `
    -Argument $arguments `
    -WorkingDirectory $projectRoot

# 仅在用户登录时运行 —— 保证有交互式桌面（前台窗口采集需要）
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Anchor 自适应断点锚定系统 — 本地行为轨迹采集（仅登录时运行，保证前台窗口采集精度）" `
    -Force | Out-Null

Write-Host ''
Write-Host "✓ 已安装计划任务 '$TaskName'" -ForegroundColor Green
Write-Host '  触发器  : 用户登录时'
Write-Host '  主体    : 当前用户（交互式会话）'
Write-Host '  重启    : 异常退出后 1 分钟重启，最多 3 次'
Write-Host '  并发    : IgnoreNew（已有实例时不再启动第二个）'

# 立即启动一次（不必等下次登录）
Write-Host ''
Write-Host '立即启动 daemon…' -ForegroundColor Cyan
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 5
Show-Status

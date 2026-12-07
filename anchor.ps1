# Anchor 端点档案（Endpoint Profiles）
#
# 目的：**在不碰任何代码的前提下**切换 LLM 端点。
#   - 本地端点（Ollama / LM Studio）→ 零出网，隐私最好
#   - 云端 API key → 质量更好，但会出网
#
# 用法（PowerShell，前台交互终端）：
#   .\anchor.ps1 local          # 用本地端点
#   .\anchor.ps1 cloud          # 用云端 API key（读环境变量）
#   .\anchor.ps1 local daemon   # 本地端点 + 启动守护进程
#   .\anchor.ps1 cloud daemon   # 云端 + 守护进程
#   .\anchor.ps1 status         # 看当前档案与连通性
#
# 隐私提醒：
#   - local 档案强制 allow_upload=false，**内容不出网**
#   - cloud 档案需要 ANCHOR_ALLOW_UPLOAD=1 才会真正发送上下文
#   - 切换档案不会改 config.yaml，改的是进程环境变量

param(
    [Parameter(Position = 0)]
    [ValidateSet('local', 'cloud', 'status')]
    [string]$Profile = 'status',

    [Parameter(Position = 1, ValueFromRemainingArguments = $true)]
    [string[]]$Rest = @()
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

function Show-Status {
    Write-Host ''
    Write-Host '=== Anchor 端点档案 ===' -ForegroundColor Cyan
    Write-Host ''
    Write-Host '可用档案：'
    Write-Host '  local  -> 本地端点 (默认 http://localhost:11434)'
    Write-Host '          seal.llm_mode=local, allow_upload=false (内容不出网)'
    Write-Host '  cloud  -> 云端 API key (读 ANCHOR_LLM_API_KEY / ANTHROPIC_AUTH_TOKEN)'
    Write-Host '          seal.llm_mode=cloud, 需要 ANCHOR_ALLOW_UPLOAD=1 才会发送上下文'
    Write-Host ''
    Write-Host '用法：'
    Write-Host '  .\anchor.ps1 local daemon      # 本地端点跑守护进程'
    Write-Host '  .\anchor.ps1 cloud daemon      # 云端跑守护进程'
    Write-Host '  .\anchor.ps1 local report      # 本地端点出报告'
    Write-Host ''
    Write-Host '当前环境：' -NoNewline
    $hasKey = [bool]($env:ANCHOR_LLM_API_KEY -or $env:ANTHROPIC_AUTH_TOKEN -or $env:ANTHROPIC_API_KEY)
    Write-Host "API key = $(if($hasKey){'已设置'}else{'未设置'})"
    Write-Host "端点     = $(if($env:ANCHOR_LLM_BASE_URL){$env:ANCHOR_LLM_BASE_URL}else{'(未设置，用 config.yaml)'})"
    Write-Host ''
    python -m anchor.cli llm-check
}

switch ($Profile) {
    'local' {
        $env:ANCHOR_LLM_MODE = 'local'
        # 注意：**不要**带 /v1 后缀。
        # LLMClient 自己会拼 /v1/messages 与 /v1/models，
        # 这里再带一次会变成 /v1/v1/... → 404。
        $env:ANCHOR_LLM_BASE_URL = 'http://localhost:11434'
        $env:ANCHOR_LLM_MODEL = 'qwen2.5:7b'
        # 本地端点也**不出网**（隐私优先）
        $env:ANCHOR_ALLOW_UPLOAD = '0'
        # 本地端点不需要云端 key，但客户端要求非空
        if (-not $env:ANCHOR_LLM_API_KEY) { $env:ANCHOR_LLM_API_KEY = 'local' }
        Write-Host '[anchor] 档案: local  (内容不出网)' -ForegroundColor Green
        if ($Rest.Count -eq 0) { Show-Status; break }
        & python -m anchor.cli @Rest
    }
    'cloud' {
        $env:ANCHOR_LLM_MODE = 'cloud'
        $env:ANCHOR_ALLOW_UPLOAD = '1'
        if (-not ($env:ANCHOR_LLM_API_KEY -or $env:ANTHROPIC_AUTH_TOKEN -or $env:ANTHROPIC_API_KEY)) {
            Write-Host '[anchor] 警告：没有找到 API key。请先设置：' -ForegroundColor Yellow
            Write-Host '         $env:ANCHOR_LLM_API_KEY = "sk-..."'
            Write-Host '  (云端会真实发送脱敏后的上下文)' -ForegroundColor Yellow
        }
        Write-Host '[anchor] 档案: cloud (会出网，已脱敏)' -ForegroundColor Green
        if ($Rest.Count -eq 0) { Show-Status; break }
        & python -m anchor.cli @Rest
    }
    'status' { Show-Status }
}

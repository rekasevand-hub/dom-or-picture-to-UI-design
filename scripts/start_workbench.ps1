# Figma Auto Agent v3.0 工作台一键启动（Windows PowerShell）
# 仅使用 omni Conda 环境，绝不回退系统 Python 3.13
$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

$candidates = @()
if ($env:CONDA_PREFIX) { $candidates += (Join-Path $env:CONDA_PREFIX "python.exe") }
$candidates += (Join-Path $env:USERPROFILE ".conda\envs\omni\python.exe")
$candidates += (Join-Path $env:USERPROFILE "miniconda3\envs\omni\python.exe")
$candidates += (Join-Path $env:USERPROFILE "anaconda3\envs\omni\python.exe")

$py = $candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
if (-not $py) {
    Write-Host "[错误] 未找到 omni Conda 环境的 Python 解释器（已检查 CONDA_PREFIX / .conda / miniconda3）。请先创建 omni 环境；绝不回退系统 Python 3.13。" -ForegroundColor Red
    exit 1
}

Write-Host "[workbench] 使用解释器: $py"
& $py -m src.workbench --open-browser @args
exit $LASTEXITCODE

@echo off
setlocal EnableExtensions
chcp 65001 >nul

rem Figma Auto Agent v3.0 工作台一键启动（仅使用 omni Conda 环境，绝不回退系统 Python 3.13）
set "REPO_ROOT=%~dp0.."
cd /d "%REPO_ROOT%"

set "PY="
if defined CONDA_PREFIX if exist "%CONDA_PREFIX%\python.exe" set "PY=%CONDA_PREFIX%\python.exe"
if not defined PY if exist "%USERPROFILE%\.conda\envs\omni\python.exe" set "PY=%USERPROFILE%\.conda\envs\omni\python.exe"
if not defined PY if exist "%USERPROFILE%\miniconda3\envs\omni\python.exe" set "PY=%USERPROFILE%\miniconda3\envs\omni\python.exe"
if not defined PY if exist "%USERPROFILE%\anaconda3\envs\omni\python.exe" set "PY=%USERPROFILE%\anaconda3\envs\omni\python.exe"

if not defined PY (
  echo [错误] 未找到 omni Conda 环境的 Python 解释器。
  echo        已检查: %%CONDA_PREFIX%%\python.exe
  echo                 %%USERPROFILE%%\.conda\envs\omni\python.exe
  echo                 %%USERPROFILE%%\miniconda3\envs\omni\python.exe
  echo        请先安装/创建 omni 环境；脚本绝不静默回退到系统 Python 3.13。
  exit /b 1
)

echo [workbench] 使用解释器: %PY%
"%PY%" -m src.workbench --open-browser %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo [workbench] 启动失败（退出码 %RC%）。
  exit /b %RC%
)
endlocal

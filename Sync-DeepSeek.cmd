@echo off
setlocal DisableDelayedExpansion
set "LITSEARCH_DSH_MODE=plugin"
if not defined LITSEARCH_DSH_WORKSPACE set "LITSEARCH_DSH_WORKSPACE=%~dp0."
if not defined LITSEARCH_DSH_PYTHON set "LITSEARCH_DSH_PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%LITSEARCH_DSH_PYTHON%" set "LITSEARCH_DSH_PYTHON=python"
"%LITSEARCH_DSH_PYTHON%" -B -X utf8 "%~dp0scripts\sync_deepseek.py" --workspace "%LITSEARCH_DSH_WORKSPACE%" %*
set "result=%errorlevel%"
if "%~1"=="" pause
exit /b %result%

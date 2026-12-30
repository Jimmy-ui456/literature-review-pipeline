@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "runner=python"
if exist ".venv\Scripts\python.exe" set "runner=.\.venv\Scripts\python.exe"
"%runner%" -B -X utf8 -m litsearch.library_assistant
set "result=%errorlevel%"
popd
if not "%result%"=="0" pause
exit /b %result%

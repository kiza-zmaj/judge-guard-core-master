@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
if exist "%USERPROFILE%\Desktop\judge-guard-core-master\.venv\Scripts\python.exe" (
  "%USERPROFILE%\Desktop\judge-guard-core-master\.venv\Scripts\python.exe" "%SCRIPT_DIR%hook_guardian.py"
  exit /b %ERRORLEVEL%
)
py -3 "%SCRIPT_DIR%hook_guardian.py" 2>nul
if %ERRORLEVEL% NEQ 9009 if %ERRORLEVEL% NEQ 103 exit /b %ERRORLEVEL%
python "%SCRIPT_DIR%hook_guardian.py"
exit /b %ERRORLEVEL%

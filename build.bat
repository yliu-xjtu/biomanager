@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv-build\Scripts\python.exe" (
    python -m venv .venv-build || goto :failed
)
".venv-build\Scripts\python.exe" -m pip install -r requirements-build.txt || goto :failed
".venv-build\Scripts\python.exe" tools\build_desktop.py || goto :failed
echo Built and checked dist\BioManager.exe
pause
exit /b 0
:failed
echo Build failed. Check the log above.
pause
exit /b 1

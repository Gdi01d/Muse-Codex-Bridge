@echo off
where py.exe >nul 2>nul
if errorlevel 1 goto python
py -3 -B "%~dp0scripts\install_bridge.py" uninstall %*
goto done
:python
python -B "%~dp0scripts\install_bridge.py" uninstall %*
:done
if errorlevel 1 exit /b 1
if "%~1"=="" pause

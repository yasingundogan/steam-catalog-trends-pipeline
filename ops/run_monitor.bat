@echo off
rem M5 - monitor.py on its own schedule, 20 minutes after each pipeline run.
cd /d "%~dp0.."
if not exist logs mkdir logs
".venv\Scripts\python.exe" src\monitor.py >> logs\monitor.log 2>&1
exit /b %ERRORLEVEL%

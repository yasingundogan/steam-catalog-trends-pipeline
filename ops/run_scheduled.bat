@echo off
rem M5 - what Windows Task Scheduler runs (ops/register_tasks.ps1 registers it).
rem Runs from the repository root with the project's virtual environment, and appends
rem everything the pipeline prints to logs\pipeline.log. The exit code is passed on.
cd /d "%~dp0.."
if not exist logs mkdir logs
".venv\Scripts\python.exe" src\run_pipeline.py --scheduled >> logs\pipeline.log 2>&1
exit /b %ERRORLEVEL%

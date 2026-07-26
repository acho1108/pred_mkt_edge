@echo off
rem Continuous prediction-market trading loop. Ctrl+C to stop.
rem Emergency stop from anywhere: create a file named KILL in this folder.
cd /d "%~dp0"
python -m pmq run
pause

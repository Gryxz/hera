@echo off
rem Double-click launcher for HERA on Windows. Runs the PowerShell script for this one process only.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup-windows.ps1" %*
pause

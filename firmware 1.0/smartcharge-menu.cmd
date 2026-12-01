@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0smartcharge-idf.ps1" -Action menu
if errorlevel 1 pause

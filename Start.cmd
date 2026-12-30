@echo off
setlocal DisableDelayedExpansion
title GeminiDock-Windows
"%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0desk.py"
if errorlevel 1 pause

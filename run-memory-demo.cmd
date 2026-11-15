@echo off
setlocal
rem CarryCode rules + project memory demo - local stub model, no network, no tokens.
rem Works from any directory; all demo files land in .demo-memory\ next to this script.
set "ROOT=%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONPATH=%ROOT%"
if not defined CARRYCODE_PYTHON set "CARRYCODE_PYTHON=python"

"%CARRYCODE_PYTHON%" "%ROOT%scripts\memory_demo.py" %*
exit /b %ERRORLEVEL%

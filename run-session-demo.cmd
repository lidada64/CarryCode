@echo off
setlocal
rem CarryCode session save/restore demo - local stub model, no network, no tokens.
rem Works from any directory; all demo files land in .demo\ next to this script.
set "ROOT=%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONPATH=%ROOT%"
if not defined CARRYCODE_PYTHON set "CARRYCODE_PYTHON=python"

"%CARRYCODE_PYTHON%" "%ROOT%scripts\session_demo.py" %*
exit /b %ERRORLEVEL%

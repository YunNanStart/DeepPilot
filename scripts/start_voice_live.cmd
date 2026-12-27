@echo off
rem DeepPilot real-microphone voice launcher (local offline ASR + DeepSeek/Kimi models).
rem Double-click to start. Speak directly (hands-free) or hold F8 to talk.
rem Important-action confirm: 5s ring (Enter = allow, Esc = cancel).
setlocal
set "ROOT=%~dp0.."
cd /d "%ROOT%"
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [DeepPilot] Missing Python venv at %PY%
  exit /b 1
)
if not exist "D:\ft-target\release\freefall-winlive.exe" (
  if not exist "%ROOT%\target\release\freefall-winlive.exe" (
    echo [DeepPilot] Missing release binary - build first via scripts\fastlane-cargo.cmd
    exit /b 1
  )
)
title DeepPilot Realtime Voice Control (speak or hold F8)
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
"%PY%" -X utf8 scripts\run_voice_live.py
endlocal

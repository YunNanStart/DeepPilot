@echo off
rem FastLane one-click real-microphone voice launcher (local models on http://127.0.0.1:18888/v1, local INT8 ASR).
rem Usage:
rem   scripts\start_fastlane.cmd [mode] [strategy] [port]
rem     mode:     drive (default) | background | dry-run | guide
rem     strategy: race (default)  | single | hedge
rem     port:     8770 (default)
setlocal
set "ROOT=%~dp0.."
set "MODE=%~1"
if "%MODE%"=="" set "MODE=drive"
set "STRATEGY=%~2"
if "%STRATEGY%"=="" set "STRATEGY=race"
set "PORT=%~3"
if "%PORT%"=="" set "PORT=8770"

set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [FastLane] Missing .venv Python at %PY% 1>&2
  exit /b 1
)

echo [FastLane] Running preflight doctor...
"%PY%" -X utf8 "%~dp0fastlane_doctor.py"
if errorlevel 1 (
  echo [FastLane] Preflight checks failed; see messages above. 1>&2
  exit /b 1
)

cd /d "%ROOT%"
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set "WINLIVE_MODE=%MODE%"
set "FASTLANE_STRATEGY=%STRATEGY%"
set "FASTLANE_PORT=%PORT%"
title FastLane Realtime Voice Control
"%PY%" -X utf8 scripts\run_voice_live.py

endlocal

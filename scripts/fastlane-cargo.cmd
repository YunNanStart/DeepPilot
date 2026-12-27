@echo off
rem FastLane MSVC build wrapper: initializes vcvars64 environment then runs cargo.
setlocal
set "VCVARS=D:\Tools\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
if not exist "%VCVARS%" (
  echo vcvars64.bat not found at %VCVARS% 1>&2
  exit /b 2
)
call "%VCVARS%" >nul
if errorlevel 1 (
  echo vcvars64 failed 1>&2
  exit /b 2
)
set "CARGO_HOME=%USERPROFILE%\.cargo"
set "RUSTUP_HOME=%USERPROFILE%\.rustup"
set "PATH=%CARGO_HOME%\bin;D:\Tools\Microsoft Visual Studio\18\BuildTools\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin;%PATH%"
if not defined CARGO_TARGET_DIR set "CARGO_TARGET_DIR=D:\ft-target"
if exist "%~dp0fastlane-sdk-env.cmd" call "%~dp0fastlane-sdk-env.cmd"
cd /d "%~dp0..\clients"
cargo %*
exit /b %errorlevel%

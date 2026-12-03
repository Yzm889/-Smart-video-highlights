@echo off
REM ============================================================
REM  FrameCut DESKTOP launcher (source mode, latest code = TEST build)
REM  Opens the native pywebview window and loads /static/desktop/index.html
REM
REM  [2026-12-02] This file must stay pure ASCII + CRLF.
REM  The old header had UTF-8 Chinese inside REM lines; cmd.exe decodes
REM  batch files with the ANSI code page (936), and a multi-byte char can
REM  swallow the line break, so cmd ran fragments as commands:
REM    '1' is not recognized ... / 'dp0' is not recognized ...
REM  That is exactly the wall of errors seen at startup. Comments only.
REM
REM  TTS weights: both builds read %LOCALAPPDATA%\FrameCut\tts2 by
REM  default (tts2_engines.TTS2_DIR), so no extra setting is needed here.
REM  Dubbing engine lives in ai_config.json -> tts_local.engine.
REM  Keep it "auto" (= IndexTTS-2 first) like the official install.
REM  "qwen3tts" designs a NEW voice for every sentence = timbre drifts.
REM ============================================================

cd /d "%~dp0"

set "PYEXE="
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PYEXE if exist "%LOCALAPPDATA%\Python\bin\python.exe" set "PYEXE=%LOCALAPPDATA%\Python\bin\python.exe"
if not defined PYEXE (
  where python >nul 2>nul && set "PYEXE=python"
)

if not defined PYEXE (
  echo [ERROR] Python 3.13 not found.
  echo Expected: %LOCALAPPDATA%\Programs\Python\Python313\python.exe
  pause
  exit /b 1
)

echo Starting FrameCut DESKTOP - source mode - latest code ...
echo A native window will open. Close that window to stop.
echo Keep this console open; it shows the server log.
echo.

"%PYEXE%" "desktop.py"

echo.
echo Desktop exited. Press any key to close.
pause >nul

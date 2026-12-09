@echo off
rem ============================================================
rem  Probe a recording of the Cosmic map data (audio ch4).
rem  Drag and drop a recording (WAV, or a video file if ffmpeg is
rem  installed) onto this file.  It reports:
rem    - the UART framing (8N1 / 8E1 ...), tones and polarity
rem    - whether the GPS altitude is height above sea level or
rem      ellipsoidal height (needs a ground segment or NNN ch3)
rem  Edit CH / NNNCH below if your channels differ.
rem ============================================================
setlocal
cd /d "%~dp0"
set "CH=4"
set "NNNCH=3"
if "%~1"=="" ( echo Drag and drop a recording onto this file. & pause & exit /b 1 )
where python >nul 2>&1 || ( echo [ERROR] python not found. Run setup_check.bat first. & pause & exit /b 1 )
python -m cosmic_decoder.probe "%~1" --channel %CH% --nnn-channel %NNNCH%
echo.
pause
endlocal

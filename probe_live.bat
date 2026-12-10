@echo off
rem ============================================================
rem  Cosmic map data - LIVE CHECK from the SDI input (no SDI output)
rem
rem  Play the recorded footage into the UltraStudio / DeckLink SDI
rem  input and start this file.  The window reports:
rem    - UART framing (8N1 / 8E1 ...), tones and polarity
rem    - whether the GPS altitude is height above sea level or
rem      ellipsoidal height (needs a ground segment or NNN audio)
rem  Press "Save result" in the window and send the text file.
rem
rem  Safe to run: no SDI output, no REF needed.
rem  Close the on-air launchers first (one input cannot be opened twice).
rem ============================================================
setlocal EnableDelayedExpansion
cd /d "%~dp0"

rem --- settings (edit for your site) ---
rem CH     = audio channel of the Cosmic map data (1-based)
rem NNNCH  = audio channel of the NNN GPS data (0 = not used)
rem VMODE  = INPUT video format. Must match the incoming SDI.
set "CH=4"
set "NNNCH=3"
set "VMODE=1080i5994"
set "INDEV=0"
set "CHANNELS=8"
set "GST1=C:\Program Files\gstreamer\1.0\msvc_x86_64\bin"
set "GST2=C:\gstreamer\1.0\msvc_x86_64\bin"
rem -------------------------------------

call :setup_path || goto :err_gst
where python >nul 2>&1 || goto :err_py
python -c "import numpy" >nul 2>&1 || goto :err_deps

python -m cosmic_decoder.probe_live --channel %CH% --nnn-channel %NNNCH% ^
    --vmode %VMODE% --in-device %INDEV% --channels %CHANNELS%
if errorlevel 1 pause
endlocal
exit /b 0

:setup_path
where gst-launch-1.0 >nul 2>&1 && exit /b 0
if exist "%GST1%\gst-launch-1.0.exe" ( set "PATH=%GST1%;%PATH%" & exit /b 0 )
if exist "%GST2%\gst-launch-1.0.exe" ( set "PATH=%GST2%;%PATH%" & exit /b 0 )
exit /b 1

:err_gst
echo.
echo [ERROR] GStreamer (gst-launch-1.0) not found.
echo   Install the Runtime AND Development installers ("Complete"),
echo   or edit GST1/GST2 at the top of this file.  Run setup_check.bat.
echo.
pause
exit /b 1

:err_deps
echo.
echo [ERROR] Required Python packages are missing.  Run setup_check.bat once.
echo.
pause
exit /b 1

:err_py
echo.
echo [ERROR] python not found.  Install Python 3.10+ ("Add python.exe to PATH").
echo.
pause
exit /b 1

@echo off
rem ============================================================
rem  Burn-in TIME ALLOWANCE calibration (run once per PC)
rem
rem  Finds the LEAST delay that does not stutter on THIS PC and saves it
rem  to burnin_margin.json. The burn-in launchers (MARGIN=auto, the
rem  default) use it from then on.
rem
rem  Before running:
rem    - Feed the SDI input with the kind of picture you normally use
rem      (recorded material is fine) and keep it playing.
rem    - The SDI output is live during the test. Do NOT run on air.
rem    - Leave the PC as in normal operation (power adapter connected,
rem      same apps open). The control UI is opened too.
rem  It takes about 15 minutes. The sender restarts several times; the
rem  output flickers between runs - that is expected.
rem
rem  Re-run after changing the PC, the capture/output box, the video
rem  format or resident software (antivirus etc.).
rem ============================================================
setlocal EnableDelayedExpansion
cd /d "%~dp0"

rem --- settings: copy them from your burn-in launcher ---
rem APP = which sender to measure with. The result is for the PC, so
rem       any of them is fine:
rem         gst_heli.app (audio CH3) / cosmic_heli.app / landmark_heli.app
set "APP=gst_heli.app"
set "UI=control_ui.py"
set "CHANNEL=2"
set "MODE=1080i5994"
set "VMODE=1080i5994"
set "INDEV=0"
set "OUTDEV=0"
set "AVOFFSET=0"
set "COMPFORMAT=auto"
rem MINUTES: change only if asked to (seconds per step)
set "MEASURE=180"
set "SEARCH=120"
set "CONFIRM=300"
set "GST1=C:\Program Files\gstreamer\1.0\msvc_x86_64\bin"
set "GST2=C:\gstreamer\1.0\msvc_x86_64\bin"
rem -------------------------------------

call :setup_path || goto :err_gst
where python >nul 2>&1 || goto :err_py

echo Starting control UI (so the PC is as busy as in normal operation)...
where pythonw >nul 2>&1 && ( start "" pythonw %UI% ) || ( start "" python %UI% )

python -m gst_heli.calibrate --app %APP% ^
    --measure-seconds %MEASURE% --search-seconds %SEARCH% --confirm-seconds %CONFIRM% ^
    --osc-control --channel %CHANNEL% --mode %MODE% --vmode %VMODE% ^
    --in-device %INDEV% --out-device %OUTDEV% --av-offset-ms %AVOFFSET% ^
    --comp-format %COMPFORMAT%
echo.
pause
endlocal
exit /b 0

:setup_path
where gst-launch-1.0 >nul 2>&1 && exit /b 0
if exist "%GST1%\gst-launch-1.0.exe" ( set "PATH=%GST1%;%PATH%" & exit /b 0 )
if exist "%GST2%\gst-launch-1.0.exe" ( set "PATH=%GST2%;%PATH%" & exit /b 0 )
exit /b 1

:err_gst
echo.
echo [ERROR] GStreamer (gst-launch-1.0) not found. Run setup_check.bat.
echo.
pause
exit /b 1

:err_py
echo.
echo [ERROR] Python not found. See README_SETUP.md.
echo.
pause
exit /b 1

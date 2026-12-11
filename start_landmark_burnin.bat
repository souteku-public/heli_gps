@echo off
rem ============================================================
rem  PLACE NAME super (audio CH4 map data, pick from candidates) - BURN-IN launcher
rem
rem  Separate application from the NNN (CH3) and MAP (CH4) ones.
rem  Same as the MAP (CH4) app, plus: the control UI lists the places
rem  from places.csv that are near the shooting point, and the operator
rem  picks one to show its NAME instead of the address.
rem  Edit the list from the UI (or open places.csv in Excel).
rem  Shows the place the CAMERA IS LOOKING AT (shooting point),
rem  computed from the aircraft position and the gimbal angles.
rem  Output: input video + audio with the super burned in, 1 SDI.
rem  Needs a full-duplex DeckLink/UltraStudio and REF.
rem
rem  Needs elevation tiles for the shooting point: run build_dem.bat
rem  once (docs\COSMIC_DEM.md).  Without them the aircraft position
rem  is shown instead.
rem
rem  NNN (CH3):  start_heli_gst.bat / start_heli_burnin.bat
rem  MAP (CH4):  start_cosmic_gst.bat / start_cosmic_burnin.bat
rem  PLACE NAME: start_landmark_gst.bat / start_landmark_burnin.bat
rem ============================================================
setlocal EnableDelayedExpansion
cd /d "%~dp0"

rem --- settings (edit for your site) ---
rem CHANNEL = audio channel of the map data, 0-based (3 = CH4)
set "CHANNEL=3"
set "MODE=1080i5994"
set "VMODE=1080i5994"
set "INDEV=0"
set "OUTDEV=0"
set "AVOFFSET=0"
rem COMPFORMAT = colour path used when compositing the super.
rem   auto  (default) keeps the input colour untouched: the pass-through
rem         picture comes out bit-identical to what came in, super-white
rem         and all (AYUV, no chroma resampling). It is also the lightest.
rem   Change this only if asked to - an empty value lets GStreamer decide,
rem   which goes via RGB and clips white (235) and shifts colour.
set "COMPFORMAT=auto"
rem MARGIN = time allowance for the burn-in output (stutter vs delay).
rem   auto   (default) use the value measured on THIS PC by
rem          calibrate_burnin.bat (saved in burnin_margin.json): the least
rem          delay that showed no stutter. Not measured yet = same as high.
rem          Run calibrate_burnin.bat once per PC (about 15 minutes).
rem   high / normal / low   fixed values (more to less delay).
rem   "comp,out" in ms, e.g. "40,40", to set it by hand.
rem   Video and audio are delayed by the same amount - lip sync is kept.
rem   The real SDI in-to-out delay is longer than these numbers (board
rem   delay is added, rounded up to whole frames) - measure it on site.
set "MARGIN=auto"
rem EXTRA: optional flags.
rem   By default the input stays 1080i - the picture is NOT touched.
rem   The super is marked interlaced so both compositor inputs match.
rem   --deinterlace
rem     Fallback only. Converts the input to progressive before
rem     compositing. Costs resolution on fast motion, so do not use it
rem     unless the default does not negotiate on your hardware.
set "EXTRA="
set "GST1=C:\Program Files\gstreamer\1.0\msvc_x86_64\bin"
set "GST2=C:\gstreamer\1.0\msvc_x86_64\bin"
rem -------------------------------------

call :setup_path || goto :err_gst
where python >nul 2>&1 || goto :err_py
python -c "import numpy, PIL" >nul 2>&1 || goto :err_deps

echo Starting sender (BURN-IN: input video+audio with super, single SDI out)...
start "PlaceName Burn-in" cmd /k python -m landmark_heli.app --source decklink --output decklink ^
    --output-mode burnin --osc-control --channel %CHANNEL% --mode %MODE% --vmode %VMODE% ^
    --in-device %INDEV% --out-device %OUTDEV% --av-offset-ms %AVOFFSET% ^
    --comp-format %COMPFORMAT% --burnin-margin %MARGIN% %EXTRA%

echo Starting control UI...
where pythonw >nul 2>&1 && ( start "" pythonw landmark_ui.py ) || ( start "" python landmark_ui.py )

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
echo.
echo   Install the Windows (MSVC 64-bit) Runtime AND Development
echo   installers from https://gstreamer.freedesktop.org/download/
echo   Choose "Complete" - "Typical" does NOT include decklink.
echo   If it is installed elsewhere, edit GST1/GST2 at the top of this file.
echo.
echo   Run  setup_check.bat  to see what is missing.
echo.
pause
exit /b 1

:err_deps
echo.
echo [ERROR] Required Python packages are missing (numpy / Pillow).
echo.
echo   Run this once on this PC:
echo.
echo       setup_check.bat
echo.
echo   (or:  python -m pip install -r requirements.txt )
echo.
pause
exit /b 1

:err_py
echo.
echo [ERROR] python not found.
echo.
echo   Install Python 3.10 or later from https://www.python.org/
echo   IMPORTANT: tick "Add python.exe to PATH" in the installer.
echo   Then run  setup_check.bat  once.
echo.
pause
exit /b 1

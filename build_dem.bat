@echo off
rem ============================================================
rem  Build elevation tiles for the Cosmic map-data application.
rem
rem  The elevation data is NOT bundled with this software.
rem  Each station downloads it and converts it here:
rem
rem   1. Open  https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-G04-d.html
rem      and download the ZIP files for your area
rem      (G04-d-11_XXXX-jgd_GML.zip , XXXX = 1st-level mesh code).
rem   2. Put the ZIP files into the  dem_src  folder next to this file.
rem   3. Double-click this file.  Tiles are written to the  dem  folder.
rem
rem  See docs\COSMIC_DEM.md for the terms of use and the credit line.
rem ============================================================
setlocal
cd /d "%~dp0"
where python >nul 2>&1 || ( echo [ERROR] python not found. Run setup_check.bat first. & pause & exit /b 1 )
if not exist dem_src mkdir dem_src
python -m cosmic_decoder.build_dem --from-zip dem_src
echo.
pause
endlocal

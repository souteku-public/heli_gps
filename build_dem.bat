@echo off
rem ============================================================
rem  Elevation data for the MAP DATA (audio CH4) application.
rem
rem  Just double-click.  Choose your region; the data is downloaded
rem  from the MLIT "National Land Numerical Information" site and
rem  converted into the  dem  folder.  Run again to add regions.
rem
rem  The data is NOT bundled with this software: each station
rem  downloads it under the site's terms of use (credit required,
rem  see docs\COSMIC_DEM.md).
rem
rem  PC without internet?  Download the ZIP files on another PC from
rem    https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-G04-d.html
rem  put them into the  dem_src  folder, then double-click this file.
rem ============================================================
setlocal
cd /d "%~dp0"
where python >nul 2>&1 || ( echo [ERROR] python not found. Run setup_check.bat first. & pause & exit /b 1 )
if not exist dem_src mkdir dem_src
python -m cosmic_decoder.build_dem --auto
echo.
pause
endlocal

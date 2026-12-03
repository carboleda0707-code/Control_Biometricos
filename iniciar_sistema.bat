@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "APP_HOST=0.0.0.0"
set "APP_PORT=8081"
set "PANEL_PORT=8501"
set "BACKEND_EXE=ControlBiometrico.exe"
set "PANEL_EXE=PanelBiometrico.exe"
set "BACKEND_PATH="
set "PANEL_PATH="

if exist "config.ini" (
    for /f "usebackq tokens=1,2 delims==" %%A in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "$c = Get-Content 'config.ini' -Raw; if ($c -match '(?ms)\[SERVER\](.*?)(?:^\[|\z)') { $s = $matches[1]; if ($s -match '(?m)^\s*HOST\s*=\s*(.+?)\s*$') { 'HOST=' + $matches[1] }; if ($s -match '(?m)^\s*PORT\s*=\s*(\d+)') { 'PORT=' + $matches[1] }; if ($s -match '(?m)^\s*PANEL_PORT\s*=\s*(\d+)') { 'PANEL_PORT=' + $matches[1] } }"`) do (
        if /i "%%A"=="HOST" if not "%%B"=="" set "APP_HOST=%%B"
        if /i "%%A"=="PORT" if not "%%B"=="" set "APP_PORT=%%B"
        if /i "%%A"=="PANEL_PORT" if not "%%B"=="" set "PANEL_PORT=%%B"
    )
)

if exist "%~dp0%BACKEND_EXE%" (
    set "BACKEND_PATH=%~dp0%BACKEND_EXE%"
) else if exist "%~dp0ControlBiometrico\%BACKEND_EXE%" (
    set "BACKEND_PATH=%~dp0ControlBiometrico\%BACKEND_EXE%"
)

if "%BACKEND_PATH%"=="" (
    echo [ERROR] No se encontro %BACKEND_EXE% en %cd% ni en ControlBiometrico\.
    pause
    exit /b 1
)

if exist "%~dp0%PANEL_EXE%" (
    set "PANEL_PATH=%~dp0%PANEL_EXE%"
) else if exist "%~dp0PanelBiometrico\%PANEL_EXE%" (
    set "PANEL_PATH=%~dp0PanelBiometrico\%PANEL_EXE%"
)

echo [1/2] Iniciando %BACKEND_EXE% en %APP_HOST%:%APP_PORT%...
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command ^
  "Start-Process -FilePath '%BACKEND_PATH%' -WorkingDirectory (Split-Path -Parent '%BACKEND_PATH%') -WindowStyle Hidden"

timeout /t 6 /nobreak >nul

if not "%PANEL_PATH%"=="" (
    echo [2/2] Iniciando %PANEL_EXE% en puerto %PANEL_PORT%...
    powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command ^
      "Start-Process -FilePath '%PANEL_PATH%' -WorkingDirectory (Split-Path -Parent '%PANEL_PATH%') -WindowStyle Hidden"
) else (
    echo [AVISO] No se encontro %PANEL_EXE% en %cd% ni en PanelBiometrico\. Solo se inicio %BACKEND_EXE%.
)

echo [OK] Servicios lanzados. Cerrando consola...
timeout /t 2 /nobreak >nul
exit /b 0
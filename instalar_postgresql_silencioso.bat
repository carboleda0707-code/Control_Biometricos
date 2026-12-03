@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "PG_INSTALLER=postgresql-17.12-2-windows-x64.exe"
set "PG_PORT=5432"
set "PG_PASS=%~1"
set "ARG_PORT=%~2"

if not "%ARG_PORT%"=="" (
    set "PG_PORT=%ARG_PORT%"
) else if exist "config.ini" (
    for /f "usebackq tokens=1,* delims==" %%A in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "$c = Get-Content 'config.ini' -Raw; if ($c -match '(?ms)^\[DATABASE\](.*?)(?:^\[|\z)') { if ($matches[1] -match '(?m)^\s*PORT\s*=\s*(\d+)') { $matches[1] } }"`) do (
        if not "%%A"=="" set "PG_PORT=%%A"
    )
)

net session >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Ejecuta este archivo como Administrador.
    pause
    exit /b 1
)

if not exist "%PG_INSTALLER%" (
    echo [ERROR] No se encontro %PG_INSTALLER% en %cd%.
    echo Copia postgresql-17.12-2-windows-x64.exe a esta carpeta antes de continuar.
    pause
    exit /b 1
)

:: Verificar si el puerto destino ya esta en uso (ej. PostgreSQL previo o embebido de BioTime)
netstat -ano | findstr /r /c:":%PG_PORT% .*LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [AVISO] El puerto TCP %PG_PORT% ya se encuentra en uso ^(LISTENING^).
    echo Si ya existe PostgreSQL o un motor embebido en este equipo, evita pisar su puerto o pasa otro puerto ^(ej. 5433^).
    pause
    exit /b 1
)

if "%PG_PASS%"=="" (
    set /p "PG_PASS=Ingresa la clave para el superusuario postgres: "
)

if "%PG_PASS%"=="" (
    echo [ERROR] La clave de postgres no puede estar vacia.
    pause
    exit /b 1
)

echo [1/2] Instalando PostgreSQL 17.12 en puerto %PG_PORT%...
"%~dp0%PG_INSTALLER%" ^
  --mode unattended ^
  --unattendedmodeui none ^
  --superpassword "%PG_PASS%" ^
  --serverport %PG_PORT% ^
  --enable-components server,commandlinetools ^
  --disable-components pgadmin,stackbuilder

if errorlevel 1 (
    echo [ERROR] Fallo la instalacion silenciosa de PostgreSQL.
    pause
    exit /b 1
)

echo [2/2] Verificando servicio de PostgreSQL...
timeout /t 8 /nobreak >nul
sc query state= running | findstr /i "postgresql" >nul 2>&1
if errorlevel 1 (
    echo [AVISO] El servicio aun no figura en ejecucion. Revisa services.msc.
    pause
    exit /b 1
) else (
    echo [OK] PostgreSQL 17.12 instalado y corriendo en el puerto %PG_PORT%.
    timeout /t 3 /nobreak >nul
)

exit /b 0
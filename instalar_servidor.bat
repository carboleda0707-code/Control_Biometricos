@echo off
setlocal EnableDelayedExpansion
:: ============================================================================
:: INSTALADOR SERVIDOR COMPILADO - BIO-CLOUD (SUBCARPETAS + CONFIG DINAMICO)
:: Ejecutar como Administrador para habilitar reglas en el Firewall de Windows
:: ============================================================================
cd /d "%~dp0"

set "BACKEND_EXE=ControlBiometrico.exe"
set "PANEL_EXE=PanelBiometrico.exe"
set "BACKEND_PATH="
set "PANEL_PATH="
set "FW_PORT=8081"
set "PG_PORT=5432"
set "DB_NAME=bananeras_db"

echo [0/5] Verificando permisos de Administrador...
net session >nul 2>&1
if errorlevel 1 (
    echo [AVISO] No se detectaron privilegios de Administrador.
    echo Haz clic derecho sobre este archivo y selecciona "Ejecutar como administrador"
    echo para garantizar la creacion de las reglas en el Firewall de Windows.
    pause
)

echo [1/5] Localizando ejecutables compilados en raiz o subcarpetas...
if exist "%~dp0%BACKEND_EXE%" (
    set "BACKEND_PATH=%~dp0%BACKEND_EXE%"
) else if exist "%~dp0ControlBiometrico\%BACKEND_EXE%" (
    set "BACKEND_PATH=%~dp0ControlBiometrico\%BACKEND_EXE%"
)

if "%BACKEND_PATH%"=="" (
    echo [ERROR] No se encontro %BACKEND_EXE% en %cd% ni en ControlBiometrico\.
    echo Copia el ejecutable compilado antes de continuar.
    pause
    exit /b 1
)
echo [OK] Backend encontrado: %BACKEND_PATH%

if exist "%~dp0%PANEL_EXE%" (
    set "PANEL_PATH=%~dp0%PANEL_EXE%"
) else if exist "%~dp0PanelBiometrico\%PANEL_EXE%" (
    set "PANEL_PATH=%~dp0PanelBiometrico\%PANEL_EXE%"
)

if not "%PANEL_PATH%"=="" (
    echo [OK] Panel encontrado: %PANEL_PATH%
) else (
    echo [AVISO] No se encontro %PANEL_EXE% en %cd% ni en PanelBiometrico\.
)

echo [2/5] Configurando config.ini...
if exist "%~dp0config.ini" (
    echo [INFO] config.ini ya existe. Se conserva la configuracion actual.
) else (
    (
    echo [DEFAULT]
    echo APP_TITLE = BioCloud - Control Inteligente de Asistencias
    echo APP_ICON = 🏢
    echo DEBUG = false
    echo TIMEZONE = America/Guayaquil
    echo CSS_FILE = styles.css
    echo PG_BIN_DIR = C:\Program Files\PostgreSQL\17\bin
    echo PG_VERSIONS_WIN = 17,16,15
    echo PG_BASE_DIRS_WIN = C:\Program Files\PostgreSQL;C:\Program Files ^(x86^)\PostgreSQL
    echo BACKUP_SUBDIR = respaldos
    echo BACKUP_SCHEDULE_FILE = programacion_respaldo.json
    echo BACKUP_POLL_SECONDS = 20
    echo PG_CMD_TIMEOUT = 300
    echo.
    echo [SERVER]
    echo HOST = 0.0.0.0
    echo PORT = 8081
    echo PANEL_HOST = 127.0.0.1
    echo PANEL_PORT = 8501
    echo.
    echo [DATABASE]
    echo HOST = localhost
    echo PORT = 5432
    echo USER = postgres
    echo PASSWORD = Litos0707
    echo NAME = bananeras_db
    echo DB_SSL_MODE = disable
    echo URL = postgresql://postgres:Litos0707@localhost:5432/bananeras_db
    echo.
    echo [SECURITY]
    echo BRIDGE_SECRET_KEY = clave_segura_puente_2026
    echo.
    echo [EMPACADORAS]
    echo CODIGOS = EMP01,EMP02,EMP03,EMP04,EMP05
    echo.
    echo [COMEDOR]
    echo HORA_INICIO = 11:00:00
    echo HORA_FIN = 14:00:00
    ) > "%~dp0config.ini"
    echo [OK] config.ini generado con valores por defecto.
    echo [AVISO] Revisa USER, PASSWORD y NAME en config.ini antes de arrancar en produccion.
)

if exist "%~dp0config.ini" (
    for /f "usebackq tokens=1,2 delims==" %%A in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "$c = Get-Content '%~dp0config.ini' -Raw; if ($c -match '(?ms)\[SERVER\](.*?)(?:^\[|\z)') { $s = $matches[1]; if ($s -match '(?m)^\s*PORT\s*=\s*(\d+)') { 'FW_PORT=' + $matches[1] } }; if ($c -match '(?ms)\[DATABASE\](.*?)(?:^\[|\z)') { $d = $matches[1]; if ($d -match '(?m)^\s*PORT\s*=\s*(\d+)') { 'PG_PORT=' + $matches[1] }; if ($d -match '(?m)^\s*NAME\s*=\s*(.+?)\s*$') { 'DB_NAME=' + $matches[1] } }"`) do (
        if /i "%%A"=="FW_PORT" if not "%%B"=="" set "FW_PORT=%%B"
        if /i "%%A"=="PG_PORT" if not "%%B"=="" set "PG_PORT=%%B"
        if /i "%%A"=="DB_NAME" if not "%%B"=="" set "DB_NAME=%%B"
    )
)

echo [3/5] Sincronizando config.ini y recursos en subcarpetas...
for %%F in ("config.ini") do (
    if exist "%~dp0%%~F" (
        if exist "%~dp0ControlBiometrico\" if not exist "%~dp0ControlBiometrico\%%~F" copy /y "%~dp0%%~F" "%~dp0ControlBiometrico\" >nul
        if exist "%~dp0PanelBiometrico\" if not exist "%~dp0PanelBiometrico\%%~F" copy /y "%~dp0%%~F" "%~dp0PanelBiometrico\" >nul
    )
)

for %%R in ("styles.css" "logo_autor.jpg" "logo_huella.jpg" "banner_CA.jpg" "banner_empleados.jpg") do (
    if exist "%~dp0%%~R" (
        if exist "%~dp0PanelBiometrico\" copy /y "%~dp0%%~R" "%~dp0PanelBiometrico\" >nul
    )
)
echo [OK] Archivos de configuracion y recursos sincronizados.

echo [4/5] Configurando reglas de Firewall de Windows (TCP %PG_PORT% y TCP %FW_PORT%)...
netsh advfirewall firewall delete rule name="BioControl PostgreSQL %PG_PORT%" >nul 2>&1
netsh advfirewall firewall add rule name="BioControl PostgreSQL %PG_PORT%" dir=in action=allow protocol=TCP localport=%PG_PORT% profile=private,domain >nul 2>&1
if errorlevel 1 (
    echo [ERROR] No se pudo crear la regla TCP %PG_PORT%. Ejecuta este .bat como Administrador.
) else (
    echo [OK] Regla Firewall activa: TCP %PG_PORT% ^(private, domain^).
)

netsh advfirewall firewall delete rule name="BioControl Servicio %FW_PORT%" >nul 2>&1
netsh advfirewall firewall add rule name="BioControl Servicio %FW_PORT%" dir=in action=allow protocol=TCP localport=%FW_PORT% profile=private,domain >nul 2>&1
if errorlevel 1 (
    echo [ERROR] No se pudo crear la regla TCP %FW_PORT%. Ejecuta este .bat como Administrador.
) else (
    echo [OK] Regla Firewall activa: TCP %FW_PORT% ^(private, domain^).
)

echo [5/5] Verificando servicio de PostgreSQL...
sc query state= running | findstr /i "postgresql" >nul 2>&1
if errorlevel 1 (
    echo [AVISO] No se detecto un servicio de PostgreSQL en ejecucion.
    echo Ejecuta primero 'instalar_postgresql_silencioso.bat' o revisa el puerto %PG_PORT%.
) else (
    echo [OK] Servicio de PostgreSQL detectado en ejecucion.
)

echo ============================================================================
echo Preparacion completada en %cd%.
echo 1. Revisa config.ini si cambias clave, usuario, puerto PG o nombre de BD.
echo 2. La base '%DB_NAME%' y sus tablas/vistas se crearan al arrancar el servidor.
echo 3. Inicia los servicios con 'iniciar_sistema.bat'.
echo ============================================================================
pause
exit /b 0
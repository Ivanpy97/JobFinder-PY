@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo =====================================
echo       JobFinder PY - Inicio local
echo =====================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo No se encontro Python en PATH.
  echo Instala Python 3.10 o superior desde https://www.python.org/downloads/windows/
  echo y marca "Add Python to PATH" durante la instalacion.
  pause
  exit /b 1
)

set "HOST=127.0.0.1"
set "PORT=8501"
set "JOBFINDER_OPEN_BROWSER=1"
set "JOBFINDER_MANAGE_OLLAMA=1"

if not exist ".venv\Scripts\python.exe" (
  echo Creando el entorno local de Python...
  python -m venv .venv
  if errorlevel 1 (
    echo No se pudo crear el entorno de Python.
    pause
    exit /b 1
  )
)

if not exist ".env" (
  echo Creando la configuracion local inicial...
  copy /Y ".env.example" ".env" >nul
  if errorlevel 1 (
    echo No se pudo crear .env. Revisa que la carpeta permita escribir archivos.
    pause
    exit /b 1
  )
)

echo.
echo Comprobando la IA local (Ollama)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_ollama.ps1"
if errorlevel 1 (
  echo.
  echo JobFinder continuara sin IA si Ollama o el modelo no pudieron prepararse.
)

REM Compatibilidad con configuraciones creadas con versiones anteriores.
if exist ia_config.bat call ia_config.bat
if exist correo_config.bat call correo_config.bat
if exist xampp_config.bat call xampp_config.bat

echo Instalando o comprobando dependencias...
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo No se pudieron instalar las dependencias. Revisa la conexion a Internet.
  pause
  exit /b 1
)

echo.
echo Iniciando JobFinder PY en http://127.0.0.1:%PORT%/
echo Deja esta ventana abierta mientras uses JobFinder.
echo Para cerrar la aplicacion, presiona Ctrl+C.
echo El navegador se abrira automaticamente.
echo.
.venv\Scripts\python.exe app.py
pause

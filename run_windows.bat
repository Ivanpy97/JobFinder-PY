@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo ==================================================
echo   JobFinder PY - Inicio rapido (ventana unica)
echo ==================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo No se encontro Python en PATH.
  echo Instala Python 3.10 o superior y marca "Add Python to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo [1/4] Creando el entorno local de Python - solo la primera vez...
  python -m venv .venv
  if errorlevel 1 (
    echo No se pudo crear el entorno de Python.
    pause
    exit /b 1
  )
)

if not exist ".env" (
  copy /Y ".env.example" ".env" >nul
)

if not exist ".venv\.deps_ok" (
  echo [2/4] Instalando dependencias de Python - solo la primera vez...
  .venv\Scripts\python.exe -m pip install -q --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo No se pudieron instalar las dependencias de Python.
    pause
    exit /b 1
  )
  echo ok > ".venv\.deps_ok"
)

if not exist ".node\node.exe" (
  where node >nul 2>nul
  if errorlevel 1 (
    echo [3/4] Preparando Node.js portatil - solo la primera vez...
    python setup_node.py
    if errorlevel 1 (
      pause
      exit /b 1
    )
  )
)

if exist ".node\node.exe" (
  set "PATH=%~dp0.node;%PATH%"
)

cd /d "%~dp0frontend"
if not exist "node_modules" (
  echo [4/4] Instalando dependencias del frontend shadcn/ui - solo la primera vez...
  call npm.cmd install --no-audit --no-fund
  if errorlevel 1 (
    echo No se pudieron instalar las dependencias del frontend.
    pause
    exit /b 1
  )
)

if not exist ".next\BUILD_ID" (
  echo Compilando frontend shadcn/ui - solo la primera vez...
  call npm.cmd run build
  if errorlevel 1 (
    echo No se pudo compilar el frontend.
    pause
    exit /b 1
  )
)

cd /d "%~dp0"
".venv\Scripts\python.exe" "%~dp0launch_app.py"
pause

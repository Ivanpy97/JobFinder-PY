# JobFinder PY

**Versión actual: 0.10.0**

Aplicación local para buscar empleos, guardar postulaciones y analizar CV. La primera ejecución prepara automáticamente el entorno de Python, instala las dependencias y abre JobFinder en el navegador.

## Inicio en Windows

1. Instala Python 3.10 o superior y marca **Add Python to PATH**.
2. Extrae el proyecto en una carpeta donde puedas guardar archivos.
3. Haz doble clic en `run_windows.bat`.
4. En el primer inicio se crea `.env`, se prepara `.venv` y se instalan los paquetes. El navegador abre JobFinder en `http://127.0.0.1:8501`.

Mantén abierta la ventana de JobFinder mientras lo uses. Presiona **Ctrl+C** para cerrarlo. La base SQLite y los archivos que subas se guardan localmente.

## Configuración opcional

Solo se distribuye un archivo `.bat`: `run_windows.bat`. La configuración local se guarda en `.env`, que se crea automáticamente a partir de `.env.example` y no se sube a Git.

JobFinder funciona sin completar esos valores. Puedes editar `.env` para activar:

- **OpenAI:** `OPENAI_API_KEY`; requiere una clave propia y puede generar cargos.
- **Correo de recuperación:** `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD` y `SMTP_FROM`.
- **MariaDB/XAMPP:** inicia MySQL y cambia `DB_BACKEND=sqlite` a `DB_BACKEND=mysql`; luego completa los valores `MYSQL_`.

Reinicia JobFinder después de cambiar `.env`. Los archivos de configuración `.bat` de versiones anteriores siguen siendo compatibles.

### IA local con Ollama

Si Ollama ya está instalado, JobFinder intenta iniciarlo automáticamente. El instalador y el modelo no vienen incluidos: el modelo puede ocupar varios GB. Para habilitarlo, instala Ollama y ejecuta una vez `ollama pull llama3.1:8b`. Sin Ollama, la app funciona sin análisis de IA.

## Datos privados

`jobfinder.db`, `private_uploads`, `.env`, configuraciones locales y logs están excluidos de Git. No compartas esos archivos; contienen datos personales o credenciales.

## Versiones y releases

El número de versión está en `VERSION` y el historial en `CHANGELOG.md`. Para crear una versión nueva, actualizar su etiqueta y preparar un release en GitHub, sigue [RELEASING.md](RELEASING.md).

## Si no inicia

- Si no encuentra Python, instala Python 3.10+ y habilita **Add Python to PATH**.
- Si falla la instalación de paquetes, revisa la conexión a Internet y vuelve a abrir `run_windows.bat`.
- Si el puerto 8501 está ocupado, cambia `PORT=8501` en `run_windows.bat`.

Esta distribución es para pruebas locales. Para compartirla por Internet con varias personas hace falta desplegarla en un servidor y configurar seguridad, HTTPS y una base de datos remota.

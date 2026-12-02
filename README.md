# JobFinder PY

**Versión actual: 0.11.5**

Aplicación local para buscar empleos, guardar postulaciones y analizar CV. La primera ejecución prepara automáticamente el entorno de Python, instala las dependencias y abre JobFinder en el navegador.

## Inicio en Windows

1. Instala Python 3.10 o superior y marca **Add Python to PATH**.
2. Extrae el proyecto en una carpeta donde puedas guardar archivos.
3. Haz doble clic en `run_windows.bat`.
4. En el primer inicio se crea `.env`, se prepara `.venv` y se instalan los paquetes. El navegador abre JobFinder en `http://127.0.0.1:8501`.

Mantén abierta la ventana de JobFinder mientras lo uses. Presiona **Ctrl+C** para cerrarlo. La base SQLite y los archivos que subas se guardan localmente.

## Configuración opcional

Inicia la aplicación con `run_windows.bat`; el asistente `setup_ollama.ps1` prepara la IA local automáticamente. La configuración local se guarda en `.env`, creado a partir de `.env.example` y excluido de Git.

JobFinder funciona sin completar esos valores. Puedes editar `.env` para activar:

- **OpenAI:** `OPENAI_API_KEY`; requiere una clave propia y puede generar cargos.
- **Correo de recuperación:** `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD` y `SMTP_FROM`.
- **MariaDB/XAMPP:** inicia MySQL y cambia `DB_BACKEND=sqlite` a `DB_BACKEND=mysql`; luego completa los valores `MYSQL_`.

Reinicia JobFinder después de cambiar `.env`. Los archivos de configuración `.bat` de versiones anteriores siguen siendo compatibles.

### IA local con Ollama

Al iniciar `run_windows.bat`, JobFinder comprueba Ollama. Si falta, descarga y valida el instalador oficial y lo instala para el usuario actual; después descarga el modelo `llama3.1:8b` si todavía no está disponible. La primera preparación necesita Internet y varios GB de espacio. Muestra el avance de la descarga de Ollama y avisa que la descarga inicial del modelo puede tardar varios minutos. La instalación espera a que termine el instalador sin quedar bloqueada por la app gráfica de Ollama. En los siguientes inicios solo verifica el modelo.

En **Mi currículum**, pulsa **Subir y analizar CV** para elegir un PDF, DOCX o TXT de hasta 5 MB; al seleccionarlo comienza la carga. La página muestra el progreso, los datos detectados y una vista previa del texto extraído. El envío también funciona si no está disponible Bootstrap desde CDN.

El inicio local permite elegir un perfil existente o crear otro sin contraseña. Los currículos, preferencias y postulaciones se guardan por perfil en la base de datos local. Desde la pantalla de perfiles también se puede eliminar un usuario y sus datos asociados.

Ollama se ejecuta durante la sesión de JobFinder y se cierra al cerrar la ventana del BAT. El inicio automático de Ollama con Windows se desactiva. Una vez descargado, el modelo puede analizar CV sin conexión a Internet. Si la descarga no está disponible, JobFinder sigue funcionando con el detector local del CV.

## Datos privados

`jobfinder.db`, `private_uploads`, `.env`, configuraciones locales y logs están excluidos de Git. No compartas esos archivos; contienen datos personales o credenciales.

## Versiones y releases

El número de versión está en `VERSION` y el historial en `CHANGELOG.md`. Para crear una versión nueva, actualizar su etiqueta y preparar un release en GitHub, sigue [RELEASING.md](RELEASING.md).

## Si no inicia

- Si no encuentra Python, instala Python 3.10+ y habilita **Add Python to PATH**.
- Si falla la instalación de paquetes, revisa la conexión a Internet y vuelve a abrir `run_windows.bat`.
- Si el puerto 8501 está ocupado, cambia `PORT=8501` en `run_windows.bat`.

Esta distribución es para pruebas locales. Para compartirla por Internet con varias personas hace falta desplegarla en un servidor y configurar seguridad, HTTPS y una base de datos remota.

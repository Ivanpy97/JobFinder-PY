# Historial de cambios

El proyecto usa versiones semánticas:

- **PATCH** (`0.10.1`): correcciones compatibles.
- **MINOR** (`0.11.0`): funciones nuevas compatibles.
- **MAJOR** (`1.0.0`): cambios incompatibles o una versión estable 1.0.

## 0.11.0 — preparación automática de IA local

- El inicio de Windows comprueba e instala Ollama si hace falta y descarga el modelo configurado si aún no está disponible.
- Ollama queda ligado a la sesión iniciada con `run_windows.bat`; se elimina su inicio automático con Windows y se cierra con la aplicación.
- Si la preparación requiere Internet y no está disponible, JobFinder continúa con el detector local del CV.

## 0.10.1 — corrección del dashboard

- Se convierten las filas SQLite del catálogo de vacantes a diccionarios antes de aplicar filtros y cálculos, evitando el error `sqlite3.Row has no attribute get`.

## 0.10.0 — versión inicial en GitHub

- Se publica la primera versión del proyecto con historial en Git.
- Se simplifica el primer inicio de Windows y la configuración local.

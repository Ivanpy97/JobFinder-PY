# Historial de cambios

El proyecto usa versiones semánticas:

- **PATCH** (`0.10.1`): correcciones compatibles.
- **MINOR** (`0.11.0`): funciones nuevas compatibles.
- **MAJOR** (`1.0.0`): cambios incompatibles o una versión estable 1.0.

## 0.11.1 — progreso de la preparación de IA

- La primera descarga de Ollama muestra una barra con MB descargados y porcentaje.
- Se informa que descargar el modelo inicial puede tardar varios minutos y requiere varios GB; Ollama muestra su progreso durante esa descarga.
- Se habilita UTF-8 en la consola de Windows para mostrar correctamente los mensajes.

## 0.11.2 — espera correcta del instalador de Ollama

- El inicio espera únicamente a que termine el instalador, aunque Ollama abra su aplicación gráfica.
- La aplicación de Ollama se mantiene oculta durante la instalación inicial; JobFinder inicia el servicio cuando está listo.

## 0.11.3 — carga de CV más clara y resistente

- Se muestra un aviso cuando todavía no se seleccionó un archivo y el nombre del CV elegido.
- El formulario de carga también funciona si Bootstrap no está disponible; antes podía cancelar el envío sin mandar el archivo.
- Los errores de tamaño y conexión ahora se explican dentro del progreso de carga.

## 0.11.4 — perfiles locales y análisis visible del CV

- El botón de carga abre el selector de archivos cuando todavía no se eligió un CV y empieza a cargarlo al seleccionarlo.
- Se muestra una vista previa del texto extraído para confirmar qué leyó el sistema.
- El acceso local permite elegir perfiles existentes o crear uno nuevo sin contraseña.

## 0.11.5 — progreso visible y administración de perfiles

- La carga del CV muestra un diálogo independiente de Bootstrap con las etapas de lectura, extracción y análisis.
- El test ATS muestra su propio progreso y lleva directamente al resultado guardado.
- Se pueden borrar perfiles desde el selector, con confirmación y eliminación de sus datos asociados.

## 0.11.0 — preparación automática de IA local

- El inicio de Windows comprueba e instala Ollama si hace falta y descarga el modelo configurado si aún no está disponible.
- Ollama queda ligado a la sesión iniciada con `run_windows.bat`; se elimina su inicio automático con Windows y se cierra con la aplicación.
- Si la preparación requiere Internet y no está disponible, JobFinder continúa con el detector local del CV.

## 0.10.1 — corrección del dashboard

- Se convierten las filas SQLite del catálogo de vacantes a diccionarios antes de aplicar filtros y cálculos, evitando el error `sqlite3.Row has no attribute get`.

## 0.10.0 — versión inicial en GitHub

- Se publica la primera versión del proyecto con historial en Git.
- Se simplifica el primer inicio de Windows y la configuración local.

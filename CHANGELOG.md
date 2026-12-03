# Historial de cambios

El proyecto usa versiones semánticas:

- **PATCH** (`0.10.1`): correcciones compatibles.
- **MINOR** (`0.11.0`): funciones nuevas compatibles.
- **MAJOR** (`1.0.0`): cambios incompatibles o una versión estable 1.0.

## 1.0.0 — Reemplazo total de UI con shadcn-dashboard-landing-template (Next.js 16 + API Flask)

- **Frontend oficial `shadcn/ui`:** se reemplazó completamente la interfaz vieja (movida a `_backup_ui_vieja/`, excluida del release) por el repositorio oficial `shadcnstore/shadcn-dashboard-landing-template` en `frontend/` (Next.js 16, Tailwind v4, Base UI, `AppSidebar`, modo claro/oscuro y `⌘K`).
- **API JSON completa en Flask (`app.py`):** endpoints `/api/*` para autenticación local por perfiles con invalidación de sesión por arranque (`SERVER_BOOT_ID`), dashboard, carga de CV con test ATS automático, preferencias sin fechas, postulaciones y portales de Paraguay.
- **Pop-up oficial `Dialog` + `Progress` de `shadcn/ui`:** al subir un CV en PDF/DOCX/TXT muestra progreso en vivo (`0–100%`), etapas reales, tiempo transcurrido y puntaje ATS inmediato al finalizar.
- **Extracción 100% dinámica de CVs:** sin catálogos fijos de profesiones, habilidades ni sectores; soporta tablas `.docx` y PDFs con kerning fragmentado.
- **Arranque unificado (`run_windows.bat`):** levanta automáticamente el backend Python (`127.0.0.1:8501`) + frontend Next.js (`127.0.0.1:3000`) y abre el navegador directo en `http://127.0.0.1:3000/login?fresh=1`.

## 0.12.0 — Rediseño completo estilo Chronicle (shadcn-dashboard-landing-template)

- **Nueva interfaz completa** inspirada en `shadcnstore/shadcn-dashboard-landing-template` (paleta Slate + Cobalt en OKLCH, tipografía `Hanken Grotesk`, modo claro y oscuro, animaciones suaves `kitEnter` y `dialogPop`).
- **Layout Inset moderno:** barra lateral limpia y espacio de trabajo principal flotante con breadcrumb, botón rápido *Subir CV* y estado en línea animado.
- **Login en pantalla dividida:** panel explicativo en 3 pasos simples a la izquierda + selector y creación de perfiles a la derecha.
- **Dashboard más amigable:** guía rápida interactiva de 3 pasos (*Subí tu CV → Revisá preferencias → Activá portales de Paraguay*), tarjetas KPI con íconos, botón *Actualizar* estable sin saltos y tarjetas de vacantes limpias.
- **Mi CV y Test ATS:** zona de carga destacada (*dropzone*), pop-up animado con porcentaje en vivo y puntaje ATS inmediato al terminar, y botón *Agregar portales de Paraguay* con tabla limpia.

## 0.11.7 — rediseño shadcn/ui, inicio limpio en Login y reparación de PDF/preferencias/búsqueda

- **Inicio obligatorio en Login:** clave de sesión efímera por arranque (`SERVER_BOOT_ID`) que invalida sesiones viejas al abrir `run_windows.bat`, apertura directa en `/login?fresh=1` con limpieza de `sessionStorage` y `Cache-Control: no-store`.
- **Carga de CV en PDF + Test ATS automático:** `POST /my-cv` devuelve JSON para el nuevo diálogo `Dialog` + `Progress` (4 etapas reales, bloqueo de doble clic y errores claros en pantalla), ejecuta el test ATS automáticamente y mejora lectura de PDFs con kerning fragmentado.
- **Preferencias de búsqueda:** guardado garantizado con `UPSERT`, sincronización de etiquetas pendientes al enviar el formulario, limpieza de caché IA y refresco automático de vacantes.
- **Búsqueda y filtros de vacantes:** búsquedas explícitas (`q`, ciudad, sector, modalidad) ya no son descartadas por el filtro estricto del perfil ni por `last_verified_at` nulo; se agrega botón **Limpiar**.
- **Rediseño visual shadcn/ui:** hoja de estilos unificada (Zinc Light/Dark) con `Card`, `Badge`, `Button`, `Input`, `Select`, `Tabs`, `Dialog` + `Progress` y notificaciones limpias.

## 0.11.6 — extracción 100% dinámica del CV, estabilidad SQLite y polish UI

- Extracción dinámica de habilidades, cargos, resumen sin encabezado y tablas DOCX para cualquier profesión u oficio (se eliminaron sesgos fijos de un solo perfil).
- Sectores del filtro del dashboard generados dinámicamente desde las vacantes y el CV del usuario.
- Se corrige el botón "Subir y analizar CV" (`type="submit"`), el import resiliente de `python-dotenv`, el modelo por defecto de OpenAI (`gpt-4o-mini`) y el cierre automático de conexiones SQLite.
- Mejoras de UX y accesibilidad: resultado ATS priorizado arriba con semáforo y criterios a mejorar primero, vista previa de CV con scroll acotado, tarjetas de vacantes más limpias con selector compacto de seguimiento, filtros por etapa en postulaciones y corrección de contraste/HTML semántico.
- Suite inicial de pruebas automatizadas con `pytest` en `tests/test_jobfinder.py`.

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

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="static/jobfinder-logo-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="static/jobfinder-logo-light.png" />
    <img alt="JobFinder PY — Menos vueltas, más oportunidades" src="static/jobfinder-logo-light.png" width="420" />
  </picture>
</p>

<p align="center">
  <strong>Buscador inteligente de empleos para Paraguay, analizador ATS de currículums y gestor de postulaciones — 100% local y privado.</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Versión-1.0.0-blue?style=flat-square" alt="Versión 1.0.0" />
  <img src="https://img.shields.io/badge/Backend-Python%20%2B%20Flask-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python + Flask" />
  <img src="https://img.shields.io/badge/Frontend-Next.js%20%2B%20shadcn%2Fui-000000?style=flat-square&logo=next.js&logoColor=white" alt="Next.js + shadcn/ui" />
  <img src="https://img.shields.io/badge/IA%20Local-Ollama%20(Llama%203.1)-10B981?style=flat-square" alt="Ollama Local" />
</p>

---

## Sobre el proyecto

**JobFinder PY** nació con una idea simple: evitar tener que recorrer decenas de portales, bolsas de trabajo y sitios corporativos todos los días sin saber qué ofertas realmente encajan con tu perfil.

Desarrollado por **Pedro Rolón** (*Ingeniero en Informática*), JobFinder PY busca **englobar todas las vacantes disponibles en Paraguay en un solo lugar**, adaptarse dinámicamente a **cualquier profesión u oficio** a partir de tu currículum y darte un diagnóstico ATS claro para mejorar tus posibilidades de pasar los filtros de selección.

## ¿Qué podés hacer con JobFinder PY?

- **Un solo lugar para las vacantes de Paraguay:** centralizá portales de empleo y sitios corporativos del país, filtrá por modalidad, ubicación o palabras clave y llevá el seguimiento de cada postulación.
- **Análisis de CV y Test ATS real:** subí tu currículum en **PDF, Word (`.docx`) o TXT** y obtené un puntaje ATS con recomendaciones concretas (estructura, encabezado, formato de columnas, logros cuantificables y palabras clave).
- **100% dinámico para cualquier profesión:** el sistema no asume un rubro fijo; extrae tus cargos, formación y habilidades directamente de tu CV.
- **Alertas automáticas cada 10 minutos:** cuando tenés preferencias configuradas, JobFinder PY busca novedades en segundo plano y te notifica directamente en el navegador si aparecen nuevas vacantes.
- **Interfaz moderna con modo claro y oscuro:** construida con **Next.js 16 + shadcn/ui**, pensada para ser clara, rápida y fácil de usar para cualquier persona.
- **Privacidad total (Local-First):** tus CVs, perfiles, preferencias y postulaciones se guardan únicamente en tu computadora (`SQLite` local). Incluso la IA corre localmente con **Ollama (`llama3.1:8b`)**.

## Inicio rápido en Windows

No necesitás instalar Node.js manualmente; el lanzador prepara todo por vos:

1. Instalá **Python 3.10 o superior** (marcando **Add Python to PATH**).
2. Descargá el último release desde [Releases](https://github.com/Pedrolonpy/JobFinder-PY/releases) y extraé el archivo ZIP en una carpeta de tu PC.
3. Hacé doble clic en **`run_windows.bat`**.
4. En el primer inicio, el asistente configurará automáticamente:
   - El entorno virtual de Python (`.venv`) y sus dependencias.
   - **Node.js portátil** (`.node`) y la compilación del frontend `shadcn/ui`.
   - **Ollama** (IA local con `llama3.1:8b`, opcional).
5. Cuando termine, se abrirá tu navegador en **`http://127.0.0.1:3000/login`**.

> Mantené abiertas las ventanas de consola mientras usás JobFinder PY. Para cerrar, simplemente cerrá las ventanas o presioná **Ctrl+C**.

## Configuración opcional (`.env`)

JobFinder PY funciona de forma inmediata sin tocar ningún archivo de configuración. Si deseás personalizar opciones avanzadas, podés editar `.env` (creado automáticamente desde `.env.example`):

- **OpenAI (opcional):** `OPENAI_API_KEY` si preferís usar la API de OpenAI en lugar de Ollama local.
- **Correo de recuperación (opcional):** `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`.
- **MariaDB / MySQL (opcional):** cambiá `DB_BACKEND=sqlite` a `DB_BACKEND=mysql` y completá las variables `MYSQL_*`.

## Actualizaciones y soporte

- **Repositorio oficial:** [https://github.com/Pedrolonpy/JobFinder-PY](https://github.com/Pedrolonpy/JobFinder-PY)
- **Nuevas versiones:** revisá la sección [Releases](https://github.com/Pedrolonpy/JobFinder-PY/releases) para descargar mejoras y correcciones.

## Datos privados

Los archivos personales (`jobfinder.db`, `private_uploads/`, `.env`, logs y entornos `.venv`/`.node`) están excluidos de Git mediante `.gitignore`. Nunca compartas tu base de datos ni tu carpeta `private_uploads` si subís cambios propios.

## Si algo no inicia

- **No encuentra Python:** instalá Python 3.10+ y marcá **Add Python to PATH**, luego volvé a abrir `run_windows.bat`.
- **Error de red en la primera instalación:** verificá tu conexión a Internet y ejecutá `run_windows.bat` nuevamente.
- **Puerto ocupado:** si los puertos `8501` (backend) o `3000` (frontend) están en uso, cerrá la aplicación que los esté ocupando y reintentá.

---

<p align="center">
  Hecho en Paraguay con dedicación para facilitar la búsqueda laboral.
</p>

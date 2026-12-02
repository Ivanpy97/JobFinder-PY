# Historial de cambios

El proyecto usa versiones semánticas:

- **PATCH** (`0.10.1`): correcciones compatibles.
- **MINOR** (`0.11.0`): funciones nuevas compatibles.
- **MAJOR** (`1.0.0`): cambios incompatibles o una versión estable 1.0.

## 0.10.1 — corrección del dashboard

- Se convierten las filas SQLite del catálogo de vacantes a diccionarios antes de aplicar filtros y cálculos, evitando el error `sqlite3.Row has no attribute get`.

## 0.10.0 — versión inicial en GitHub

- Se publica la primera versión del proyecto con historial en Git.
- Se simplifica el primer inicio de Windows y la configuración local.

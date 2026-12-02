# Publicar una versión

1. Actualiza el número en `VERSION` y añade los cambios a `CHANGELOG.md`.
2. Guarda y sube esos cambios a la rama `main`:

   ```bash
   git add .
   git commit -m "Release v0.11.1"
   git push
   ```

3. Crea una etiqueta con el mismo número y súbela:

   ```bash
   git tag v0.11.1
   git push origin v0.11.1
   ```

4. En GitHub abre **Releases → Draft a new release**, selecciona la etiqueta y
   copia la sección correspondiente de `CHANGELOG.md` en las notas.

Usa `PATCH` para arreglos, `MINOR` para funciones nuevas compatibles y `MAJOR`
para cambios incompatibles. No incluyas `.env`, bases de datos ni archivos de
CV en una publicación.

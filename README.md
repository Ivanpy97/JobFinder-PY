# JobFinder PY — guía para probar en Windows

Este paquete instala JobFinder para uso local en una computadora. Cada persona tendrá sus propios usuarios, preferencias, postulaciones y archivos.

## Requisitos

- Windows 10 u 11.
- Python 3.10 o superior. Durante la instalación de Python, marca **Add Python to PATH**.
- Conexión a Internet durante la primera ejecución para descargar las dependencias y consultar portales.

No hace falta instalar XAMPP ni configurar MySQL para probar la aplicación. Por defecto usa SQLite local.

## Instalación y primer inicio

1. Descarga y extrae el ZIP completo en una carpeta donde tu usuario pueda guardar archivos, por ejemplo `Documentos\JobFinder`.
2. Abre la carpeta extraída.
3. Haz doble clic en `run_windows.bat`.
4. La primera ejecución crea un entorno de Python e instala las dependencias. Puede tardar unos minutos.
5. Cuando aparezca el mensaje de inicio, abre [http://127.0.0.1:8501](http://127.0.0.1:8501) en el navegador.
6. Selecciona **Crear cuenta** y configura las preferencias de búsqueda o analiza un CV.

Deja abierta la ventana negra de JobFinder mientras uses la aplicación. Para cerrarla, vuelve a esa ventana y presiona **Ctrl+C**. Los datos quedan guardados en esa computadora para la próxima vez.

## Base de datos y archivos

- La base local `jobfinder.db` se crea automáticamente junto a la aplicación.
- Los CV se guardan localmente en `private_uploads`.
- No copies tu base de datos ni tu carpeta `private_uploads` al compartir el ZIP. Cada persona debe empezar con sus propios datos.

## IA opcional

JobFinder comprueba Ollama al iniciar. Si está instalado pero el servicio está apagado, intenta iniciarlo en segundo plano. Para análisis local, instala Ollama y descarga un modelo compatible; por defecto se busca `llama3.1:8b`. La primera descarga del modelo es manual y se hace una sola vez con `ollama pull llama3.1:8b`. El modelo no se incluye en el ZIP porque ocupa varios GB. Si Ollama o el modelo no están disponibles, la app sigue funcionando sin análisis de IA y lo indica en pantalla.

La alternativa OpenAI requiere una clave propia y puede generar cargos. Si la persona decide configurarla, debe copiar `ia_config.example.bat` como `ia_config.bat` y poner su clave en ese archivo. No debe compartir ese archivo.

## Correo de recuperación de contraseña

El correo de recuperación es opcional y necesita credenciales SMTP propias. Para activarlo, copia `correo_config.example.bat` como `correo_config.bat`, completa los valores del proveedor y reinicia JobFinder. No compartas el archivo configurado.

## XAMPP opcional

Para usar MariaDB de XAMPP en vez de SQLite:

1. Inicia **MySQL** en XAMPP.
2. Copia `xampp_config.example.bat` como `xampp_config.bat`.
3. Revisa el usuario, contraseña y puerto en `xampp_config.bat`.
4. Ejecuta `run_windows.bat`.

Para una prueba normal, se recomienda dejar SQLite, que no requiere pasos adicionales.

## Qué hacer si no inicia

- Si indica que no encuentra Python, reinstala Python 3.10+ y marca **Add Python to PATH**.
- Si falla la instalación de paquetes, revisa la conexión a Internet y vuelve a abrir `run_windows.bat`.
- Si el puerto 8501 está ocupado, cambia `PORT=8501` en `run_windows.bat` por otro, por ejemplo `8502`, y abre el puerto correspondiente en el navegador.
- Las fuentes consultan portales públicos; algunos sitios pueden bloquear consultas automáticas o no exponer sus avisos.

## Alcance de esta versión

Esta distribución es para pruebas locales. La dirección `127.0.0.1` solo funciona en la computadora donde se ejecuta JobFinder. Para compartirlo por Internet con varias personas hace falta desplegarlo en un servidor de producción y configurar seguridad, HTTPS y una base de datos remota.

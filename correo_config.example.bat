@echo off
REM Copiá este archivo como correo_config.bat y completá los datos de tu proveedor SMTP.
REM No compartas este archivo: contiene credenciales de correo.
set SMTP_HOST=smtp.gmail.com
set SMTP_PORT=587
REM Usa starttls para 587; ssl para 465. Algunos proveedores usan otros puertos.
set SMTP_SECURITY=starttls
set SMTP_USER=tu_correo@gmail.com
set SMTP_PASSWORD=CONTRASENA_DE_APLICACION
set SMTP_FROM=tu_correo@gmail.com

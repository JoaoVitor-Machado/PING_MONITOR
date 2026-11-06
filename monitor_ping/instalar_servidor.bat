@echo off
rem Botao direito > Executar como administrador.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0instalar_servidor.ps1"
pause

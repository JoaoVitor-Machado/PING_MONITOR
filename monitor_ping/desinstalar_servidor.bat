@echo off
rem Botao direito > Executar como administrador.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0desinstalar_servidor.ps1"
pause

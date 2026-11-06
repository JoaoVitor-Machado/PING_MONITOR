@echo off
rem Inicia o Monitor de Filiais em segundo plano (sem janela) e abre o painel. Uso no PC; no servidor use instalar_servidor.bat.
set "PYW="
for %%P in ("%ProgramFiles%\Python313\pythonw.exe" "%ProgramFiles%\Python312\pythonw.exe" "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe") do if not defined PYW if exist %%P set "PYW=%%~P"
if not defined PYW set "PYW=pythonw.exe"
start "" "%PYW%" "%~dp0monitor_ping.py" %*

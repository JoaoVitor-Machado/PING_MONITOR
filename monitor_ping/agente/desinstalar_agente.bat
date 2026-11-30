@echo off
rem ==========================================================================
rem  Supertex - Agente corporativo de inventario (desinstalador)
rem  Executar como ADMINISTRADOR. Remove a tarefa agendada e a pasta do agente.
rem  O registro do PC continua no painel do Monitor de Filiais ate alguem remover.
rem  Por GPO: desinstalar_agente.bat /silencioso
rem ==========================================================================
setlocal
title Supertex - Desinstalar agente de inventario
if /i "%~1"=="/silencioso" set "AGENTE_SEM_PAUSA=1"
net session >nul 2>&1
if errorlevel 1 (
  echo.
  echo  Este desinstalador precisa ser executado como ADMINISTRADOR.
  echo.
  if not defined AGENTE_SEM_PAUSA pause
  exit /b 1
)
set "PASTA=%ProgramData%\Supertex\AgenteInventario"
schtasks /Query /TN "\Supertex\Agente de Inventario" >nul 2>&1
if errorlevel 1 (
  echo Tarefa agendada do agente nao encontrada.
) else (
  schtasks /Delete /TN "\Supertex\Agente de Inventario" /F >nul
  echo Tarefa agendada removida.
)
if exist "%PASTA%" (
  rmdir /s /q "%PASTA%"
  echo Pasta do agente apagada.
) else (
  echo Pasta do agente nao encontrada.
)
echo.
echo Agente de inventario desinstalado.
if not defined AGENTE_SEM_PAUSA pause
exit /b 0

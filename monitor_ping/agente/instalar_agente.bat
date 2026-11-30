@echo off
rem ==========================================================================
rem  Supertex - Agente corporativo de inventario (instalador)
rem  Gerado pelo Monitor de Filiais em __GERADO__ para __SERVIDOR__
rem  Executar UMA vez em cada computador, como ADMINISTRADOR.
rem  Instala em C:\ProgramData\Supertex\AgenteInventario e cria a tarefa agendada
rem  "\Supertex\Agente de Inventario" (conta SYSTEM, sem janela, a cada 5 minutos).
rem  Rodar de novo apenas atualiza (nao duplica). Por GPO: instalar_agente.bat /silencioso
rem  O script do agente (PowerShell) vai no fim deste arquivo, depois da linha #AGENTE_PS1#.
rem ==========================================================================
setlocal
title Supertex - Agente de Inventario
if /i "%~1"=="/silencioso" set "AGENTE_SEM_PAUSA=1"
net session >nul 2>&1
if errorlevel 1 (
  echo.
  echo  Este instalador precisa ser executado como ADMINISTRADOR.
  echo  Clique com o botao direito no arquivo e escolha "Executar como administrador".
  echo.
  if not defined AGENTE_SEM_PAUSA pause
  exit /b 1
)
set "AGENTE_BAT=%~f0"
set "AGENTE_TMP=%TEMP%\supertex_agente_%RANDOM%%RANDOM%.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$t=[IO.File]::ReadAllText($env:AGENTE_BAT); $m='#'+'AGENTE_PS1'+'#'; $i=$t.LastIndexOf($m); if ($i -lt 0) { exit 2 }; [IO.File]::WriteAllText($env:AGENTE_TMP, $t.Substring($i + $m.Length).TrimStart(), (New-Object Text.UTF8Encoding $true))"
if errorlevel 1 (
  echo Instalador incompleto. Baixe de novo no painel: Cadastro, Agente de inventario.
  if not defined AGENTE_SEM_PAUSA pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%AGENTE_TMP%" -Instalar
set "RC=%errorlevel%"
del /q "%AGENTE_TMP%" >nul 2>&1
echo.
if "%RC%"=="0" (echo Pronto. Pode fechar esta janela.) else (echo A instalacao falhou. Veja a mensagem acima.)
if not defined AGENTE_SEM_PAUSA pause
exit /b %RC%

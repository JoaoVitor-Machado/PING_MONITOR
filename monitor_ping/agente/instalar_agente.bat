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
rem v3.15: o agente precisa do PowerShell 4 ou mais novo e do .NET 4.5 ou mais novo, por causa do TLS 1.2.
rem O Windows 7 vem com PowerShell 2.0: instalar antes o .NET 4.8 e o WMF 5.1, ver preparar_win7.bat.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$r=0; try { $r=[int](Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full' -ErrorAction Stop).Release } catch {}; if ($PSVersionTable.PSVersion.Major -lt 4 -or $r -lt 378389) { exit 3 }"
if errorlevel 3 (
  echo.
  echo  Este Windows ainda nao tem o que o agente precisa: PowerShell 4 ou mais novo e .NET 4.5 ou mais novo.
  echo  Windows 7: instale o .NET Framework 4.8 e depois o WMF 5.1 - KB3191566, reinicie o PC
  echo  e rode este instalador de novo. Para muitos PCs use o preparar_win7.bat por GPO.
  echo.
  if not defined AGENTE_SEM_PAUSA pause
  exit /b 3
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

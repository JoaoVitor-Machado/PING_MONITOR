@echo off
rem ==========================================================================
rem  Supertex - Preparar o Windows 7 para o agente de inventario (Monitor de Filiais v3.15)
rem  Instala o .NET Framework 4.8 e o WMF 5.1 (PowerShell 5.1), que o agente precisa no Windows 7.
rem
rem  Uso por GPO: Configuracao do Computador, Scripts, Inicializacao (roda como SYSTEM):
rem     script:     \\servidor\compartilhamento\preparar_win7.bat
rem     parametro:  \\servidor\compartilhamento\win7
rem  Manual: preparar_win7.bat \\servidor\compartilhamento\win7   (como administrador)
rem
rem  A pasta do parametro precisa ter, baixados do site da Microsoft pela TI:
rem     ndp48-x86-x64-allos-enu.exe            .NET Framework 4.8, instalador offline
rem     Win7AndW2K8R2-KB3191566-x64.msu        WMF 5.1 para Windows 7 64 bits (tirar de dentro do .zip)
rem     Win7-KB3191566-x86.msu                 WMF 5.1 para Windows 7 32 bits (tirar de dentro do .zip)
rem  A conta do computador precisa ler essa pasta (permissao de leitura para "Computadores do dominio").
rem
rem  NAO reinicia o PC: o WMF 5.1 passa a valer no proximo reinicio normal.
rem  Pode rodar a cada inicializacao: o que ja estiver instalado e pulado. Fora do Windows 7 nao faz nada.
rem  Precisa do Windows 7 SP1. Log: C:\ProgramData\Supertex\preparar_win7.log
rem ==========================================================================
setlocal EnableExtensions
set "ORIGEM=%~1"
set "LOGDIR=%ProgramData%\Supertex"
set "LOG=%LOGDIR%\preparar_win7.log"

rem so Windows 7 / Server 2008 R2 (versao 6.1); nos outros nao faz nada
ver | "%SystemRoot%\System32\find.exe" " 6.1." >nul || exit /b 0
if not exist "%LOGDIR%" mkdir "%LOGDIR%"

net session >nul 2>&1
if errorlevel 1 (
  call :log "ERRO: precisa rodar como administrador ou pela GPO de inicializacao."
  exit /b 1
)
if "%ORIGEM%"=="" (
  call :log "ERRO: informe a pasta dos instaladores. Exemplo: preparar_win7.bat \\servidor\compartilhamento\win7"
  exit /b 1
)
if not exist "%ORIGEM%\" (
  call :log "ERRO: pasta dos instaladores inacessivel: %ORIGEM%"
  exit /b 1
)
ver | "%SystemRoot%\System32\find.exe" ".7601" >nul || (
  call :log "ERRO: Windows 7 sem o Service Pack 1. Instale o SP1 antes."
  exit /b 1
)

set "ARQ=x86"
set "REGV="
if /i "%PROCESSOR_ARCHITECTURE%"=="AMD64" set "ARQ=x64"
if defined PROCESSOR_ARCHITEW6432 set "ARQ=x64"
if "%ARQ%"=="x64" set "REGV=/reg:64"
set "WUSA=%SystemRoot%\System32\wusa.exe"
if exist "%SystemRoot%\Sysnative\wusa.exe" set "WUSA=%SystemRoot%\Sysnative\wusa.exe"

rem ---------------------------------------------------------------- .NET Framework 4.8 (Release 528040 ou mais)
set "REL=0"
for /f "tokens=3" %%a in ('reg query "HKLM\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full" /v Release %REGV% 2^>nul ^| "%SystemRoot%\System32\find.exe" /i "Release"') do set /a REL=%%a
if %REL% GEQ 528040 goto :dotnet_ok
set "NET=%ORIGEM%\ndp48-x86-x64-allos-enu.exe"
if not exist "%NET%" (
  call :log "ERRO: falta o ndp48-x86-x64-allos-enu.exe em %ORIGEM%"
  exit /b 2
)
call :log "Instalando o .NET Framework 4.8 - Release atual %REL%; pode levar varios minutos..."
"%NET%" /q /norestart
set "RC=%errorlevel%"
if "%RC%"=="0" goto :dotnet_instalado
if "%RC%"=="3010" goto :dotnet_instalado
if "%RC%"=="1641" goto :dotnet_instalado
call :log "ERRO: o .NET Framework 4.8 terminou com o codigo %RC%. Tenta de novo na proxima inicializacao."
exit /b 2
:dotnet_instalado
call :log ".NET Framework 4.8 instalado - codigo %RC%."
goto :wmf
:dotnet_ok
call :log ".NET ja instalado - Release %REL%."

rem ---------------------------------------------------------------- WMF 5.1 (PowerShell 5.1)
:wmf
set "PSV=0"
for /f "tokens=3" %%a in ('reg query "HKLM\SOFTWARE\Microsoft\PowerShell\3\PowerShellEngine" /v PowerShellVersion %REGV% 2^>nul ^| "%SystemRoot%\System32\find.exe" /i "PowerShellVersion"') do set "PSV=%%a"
if "%PSV:~0,2%"=="5." (
  call :log "PowerShell %PSV% ja instalado. Este PC esta pronto para o instalar_agente.bat."
  exit /b 0
)
if "%ARQ%"=="x64" (set "MSU=%ORIGEM%\Win7AndW2K8R2-KB3191566-x64.msu") else (set "MSU=%ORIGEM%\Win7-KB3191566-x86.msu")
if not exist "%MSU%" (
  call :log "ERRO: falta o %MSU% - tire o .msu de dentro do .zip do WMF 5.1."
  exit /b 3
)
call :log "Instalando o WMF 5.1 %ARQ% - PowerShell atual %PSV%..."
"%WUSA%" "%MSU%" /quiet /norestart
set "RC=%errorlevel%"
if "%RC%"=="0" goto :wmf_instalado
if "%RC%"=="3010" goto :wmf_instalado
if "%RC%"=="2359302" (
  call :log "WMF 5.1 ja instalado, esperando o reinicio do PC."
  exit /b 0
)
call :log "ERRO: o WMF 5.1 terminou com o codigo %RC%. Tenta de novo na proxima inicializacao."
exit /b 3
:wmf_instalado
call :log "WMF 5.1 instalado - codigo %RC%. Vale depois do proximo reinicio; o PC NAO foi reiniciado."
exit /b 0

:log
>>"%LOG%" echo %date% %time% %COMPUTERNAME% %~1
echo %~1
exit /b 0

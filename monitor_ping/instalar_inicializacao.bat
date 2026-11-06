@echo off
rem PC: faz o monitor iniciar quando ESTE usuario entrar no Windows. No servidor use instalar_servidor.bat.
set "PYW="
for %%P in ("%ProgramFiles%\Python313\pythonw.exe" "%ProgramFiles%\Python312\pythonw.exe" "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe") do if not defined PYW if exist %%P set "PYW=%%~P"
if not defined PYW ( echo Python nao encontrado. & pause & exit /b 1 )
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\Monitor de Filiais.lnk'); $s.TargetPath='%PYW%'; $s.Arguments='\"%~dp0monitor_ping.py\" --sem-navegador'; $s.WorkingDirectory='%~dp0'; $s.Save(); 'Atalho criado em: '+[Environment]::GetFolderPath('Startup')"
pause

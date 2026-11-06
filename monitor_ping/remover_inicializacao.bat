@echo off
rem PC: tira o monitor da inicializacao do Windows (nao para o que esta rodando).
powershell -NoProfile -Command "foreach ($n in 'Monitor de Filiais','Monitor de Ping') { $a=[Environment]::GetFolderPath('Startup')+'\'+$n+'.lnk'; if (Test-Path $a) { Remove-Item $a; 'Removido: '+$a } }"
pause

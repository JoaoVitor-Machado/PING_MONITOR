# Monitor de Filiais - instala no servidor como tarefa agendada.
# - roda como SYSTEM, sem ninguem logado
# - inicia com o Windows e, a cada 5 minutos, religa o monitor se ele tiver parado
# - libera a porta do painel no firewall (rede de dominio/privada)
# Rodar como administrador (instalar_servidor.bat faz isso).
$ErrorActionPreference = 'Stop'
$tarefa = 'Monitor de Filiais'
$pasta = $PSScriptRoot

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Write-Host 'Precisa rodar como administrador: botao direito em instalar_servidor.bat > Executar como administrador.' -ForegroundColor Red; exit 1 }

$pyw = Get-ChildItem "$env:ProgramFiles\Python3*\pythonw.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
if (-not $pyw) {
    Write-Host 'Python nao encontrado em C:\Program Files.' -ForegroundColor Red
    Write-Host 'Instale o Python 3.12 para TODOS os usuarios:  python-3.12.10-amd64.exe /quiet InstallAllUsers=1 PrependPath=1'
    exit 1
}
$py = Join-Path $pyw.DirectoryName 'python.exe'
Write-Host "Python: $($pyw.FullName)"
if ($pasta -like "$env:USERPROFILE*" -or $pasta -like '*OneDrive*') {
    Write-Host "Aviso: a pasta $pasta fica no perfil de um usuario. No servidor prefira C:\MonitorPing." -ForegroundColor Yellow
}

# le porta/endereco do config.ini (cria o config padrao se nao existir)
$info = & $py "$pasta\monitor_ping.py" --info | ConvertFrom-Json
if (-not $info) { Write-Host 'Nao consegui ler o config.ini (veja monitor.log).' -ForegroundColor Red; exit 1 }

# tarefa agendada
$acao = New-ScheduledTaskAction -Execute $pyw.FullName -Argument "`"$pasta\monitor_ping.py`" --sem-navegador" -WorkingDirectory $pasta
$noBoot = New-ScheduledTaskTrigger -AtStartup
$vigia = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$quem = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
# sem limite de tempo (o padrao do Windows mata a tarefa em 3 dias); IgnoreNew = o gatilho de 5 min nao abre um segundo monitor
$conf = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
if (Get-ScheduledTask -TaskName $tarefa -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName $tarefa -ErrorAction SilentlyContinue }
Register-ScheduledTask -TaskName $tarefa -Action $acao -Trigger $noBoot, $vigia -Principal $quem -Settings $conf -Force `
    -Description "Monitor de ping das filiais (v3, alarme sonoro no painel). Painel na porta $($info.porta). Pasta: $pasta" | Out-Null
Write-Host "Tarefa agendada '$tarefa' criada (SYSTEM, ao iniciar o Windows + vigia a cada 5 min)."

# firewall
Get-NetFirewallRule -DisplayName "$tarefa*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
if ($info.endereco -ne '127.0.0.1') {
    New-NetFirewallRule -DisplayName "$tarefa (porta $($info.porta))" -Direction Inbound -Protocol TCP -LocalPort $info.porta -Action Allow -Profile Domain, Private | Out-Null
    Write-Host "Firewall: porta $($info.porta) liberada (redes de dominio e privada)."
    if ($info.porta_agente) {
        New-NetFirewallRule -DisplayName "$tarefa (agentes de inventario, porta $($info.porta_agente))" -Direction Inbound -Protocol TCP -LocalPort $info.porta_agente -Action Allow -Profile Domain, Private | Out-Null
        Write-Host "Firewall: porta $($info.porta_agente) liberada para os agentes de inventario dos PCs (HTTPS)."
    }
    if (-not $info.senha) { Write-Host 'Aviso: painel aberto para a rede SEM senha. Preencha [web] usuario e senha no config.ini.' -ForegroundColor Yellow }
} else {
    Write-Host 'Firewall: nada liberado ([web] endereco = 127.0.0.1, painel so abre no proprio servidor).' -ForegroundColor Yellow
}

# inicia e confere
Start-ScheduledTask -TaskName $tarefa
Start-Sleep -Seconds 6
try {
    Invoke-WebRequest "http://localhost:$($info.porta)/" -UseBasicParsing -TimeoutSec 10 | Out-Null
    $ok = $true
} catch {
    $ok = $_.Exception.Response -and [int]$_.Exception.Response.StatusCode -eq 401  # pediu senha = esta no ar
}
if ($ok) {
    Write-Host "Monitor no ar. Painel: $($info.link)" -ForegroundColor Green
} else {
    Write-Host "O monitor nao respondeu na porta $($info.porta). Veja $pasta\monitor.log" -ForegroundColor Red
    exit 1
}

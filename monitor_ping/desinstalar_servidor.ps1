# Monitor de Filiais - remove a tarefa agendada e a regra de firewall (nao apaga a pasta nem o historico).
$tarefa = 'Monitor de Filiais'
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Write-Host 'Precisa rodar como administrador.' -ForegroundColor Red; exit 1 }
if (Get-ScheduledTask -TaskName $tarefa -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $tarefa -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $tarefa -Confirm:$false
    Write-Host "Tarefa '$tarefa' parada e removida."
} else { Write-Host "Tarefa '$tarefa' nao existe." }
Get-NetFirewallRule -DisplayName "$tarefa*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
Write-Host 'Regra de firewall removida (se existia). A pasta e o historico (monitor.db) continuam la.'

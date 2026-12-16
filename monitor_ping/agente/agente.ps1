param([switch]$Instalar, [switch]$Desinstalar, [switch]$Agora, [switch]$PosAtualizacao, [string]$De = '')
# ============================================================================================
# Supertex - Agente corporativo de inventario
# Envia ao Monitor de Filiais (servidor da TI) os dados de REDE, SISTEMA e HARDWARE deste PC:
#   nome, IP, mascara, gateway, MAC, DNS, usuario logado, Windows, fabricante/modelo/serie,
#   processador, memoria e discos.
# Monitoramento (v1.1): espaco de cada unidade (C:, D:...), uso da memoria RAM, os 15 processos
#   que mais usam memoria (so nome e memoria) e a lista de programas instalados (nome, versao,
#   fabricante, data).
# NAO coleta senhas, arquivos, documentos, titulos de janela nem historico de navegacao.
# Fica em C:\ProgramData\Supertex\AgenteInventario e roda pela tarefa agendada
# "\Supertex\Agente de Inventario" (conta SYSTEM, sem janela) ao ligar o Windows e a cada 5 min.
# Envia quando o cadastro muda e a cada 15 min (o servidor pode mudar esse intervalo); a lista de
# programas so vai quando muda. Erros: agente.log na mesma pasta.
# Atualizacao automatica (v1.2): quando o servidor publica outra versao, o agente baixa pelo mesmo
# HTTPS, confere tamanho, SHA-256, sintaxe, versao e servidor/chave/certificado, troca o arquivo de
# uma vez (o anterior fica em agente.ps1.anterior), roda a versao nova e, se ela falhar, volta sozinho.
# AnyDesk (v1.3): so o numero do AnyDesk (ad.anynet.id do system.conf), para achar o PC no acesso
# remoto. NAO le o service.conf (onde o AnyDesk guarda a senha de acesso sem confirmacao).
# Rede (v1.4): so a QUANTIDADE de bytes recebidos/enviados pela placa de rede em uso (contador do
# Windows), para o painel mostrar o consumo de download/upload. Nao le o conteudo nem os sites.
# Servicos (v1.5): so a situacao (rodando/parado e tipo de inicio) dos servicos do Windows que a TI
# colocou na lista do painel. Reinicia um servico quando o painel pede, e SO se ele estiver nessa lista;
# cada pedido e o resultado ficam no agente.log e no painel.
# Desinstalar programa (v1.6): so quando o painel pede, e o painel so pede para programa NEGADO neste PC.
#   O servidor manda nome e versao; o comando de desinstalacao vem do registro deste PC (MSI ou o modo
#   silencioso do proprio programa). Sem modo silencioso: nada feito. Nunca reinicia o PC.
# Windows 7 (v1.7): precisa do WMF 5.1 (PowerShell 5.1) e do .NET 4.8. Sem os comandos do Windows 8+,
#   a tarefa agendada e criada pelo schtasks (XML), o consumo de rede vem do .NET e o tipo de inicio
#   dos servicos vem do WMI. O tipo do disco (SSD/HD) fica em branco no Windows 7.
# Renomear e reiniciar o PC (v1.8): so quando o painel pede (com usuario e senha no painel). Renomear usa o
#   Rename-Computer e NAO reinicia (o nome vale depois do proximo reinicio). Reiniciar: na hora marcada o usuario
#   recebe o aviso do Windows e o PC reinicia 10 min depois; se o PC ligou depois da hora marcada, conta como feito.
# Windows 8.1 (v1.9): a tarefa agendada e criada pelo XML (como no Windows 7): o New-ScheduledTaskTrigger do 8.1
#   exige a duracao da repeticao, que o Windows 10+ recusa como "sem fim". Erro na instalacao aparece na tela.
# Reinstalar (v1.10): a protecao da pasta vale so para a pasta (os arquivos herdam). Ate a 1.9, rodar o .bat de
#   novo deixava os arquivos que ja existiam sem nenhuma permissao (nem o SYSTEM lia o agente.ps1); a 1.10 conserta.
# Desinstalar: desinstalar_agente.bat (como administrador) ou pelo painel do monitor.
# Gerado pelo Monitor de Filiais em __GERADO__ para __SERVIDOR__
# ============================================================================================
$ErrorActionPreference = 'Stop'
$AgenteVersao = '1.10'
$Servidor = '__SERVIDOR__'
$Chave = '__CHAVE__'
$Pino = '__PINO__'
$Pasta = Join-Path $env:ProgramData 'Supertex\AgenteInventario'
$TarefaNome = 'Agente de Inventario'
$TarefaPasta = '\Supertex\'
$ArqLog = Join-Path $Pasta 'agente.log'
$ArqEstado = Join-Path $Pasta 'estado.json'
$ArqInstalacao = Join-Path $Pasta 'instalacao.txt'
$ArqAppsUsuarios = Join-Path $Pasta 'apps_usuarios.json'
$ArqAgente = Join-Path $Pasta 'agente.ps1'
$ArqNovo = Join-Path $Pasta 'agente.ps1.novo'
$ArqAnterior = Join-Path $Pasta 'agente.ps1.anterior'
$ArqTrava = Join-Path $Pasta 'atualizando.trava'
$IntervaloPadraoMin = 15   # envio de disco/memoria/processos; o servidor manda o valor do config.ini
$script:ErroRegistrado = $false
$script:SemComandos = $false

function Escrever-Log([string]$Msg) {
    try {
        if (-not (Test-Path $Pasta)) { return }
        if ((Test-Path $ArqLog) -and (Get-Item $ArqLog).Length -gt 1MB) { Move-Item $ArqLog "$ArqLog.1" -Force }
        $Msg = ($Msg -replace '\s*[\r\n]+\s*', ' ').Trim()   # uma linha por registro
        Add-Content -Path $ArqLog -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $Msg) -Encoding UTF8
    } catch {}
}

function Txt($v) {
    if ($null -eq $v) { return '' }
    return (([string]$v) -replace '\s+', ' ').Trim()
}

function Ler-Wmi([string]$Classe, [string]$Filtro) {
    try {
        if (Get-Command Get-CimInstance -ErrorAction SilentlyContinue) {
            if ($Filtro) { return @(Get-CimInstance -ClassName $Classe -Filter $Filtro -ErrorAction Stop) }
            return @(Get-CimInstance -ClassName $Classe -ErrorAction Stop)
        }
        if ($Filtro) { return @(Get-WmiObject -Class $Classe -Filter $Filtro -ErrorAction Stop) }
        return @(Get-WmiObject -Class $Classe -ErrorAction Stop)
    } catch {
        Escrever-Log "Aviso: nao consegui ler $Classe ($($_.Exception.Message))"
        return @()
    }
}

function Serie-Valida($s) {
    $s = Txt $s
    if ($s.Length -lt 3) { return '' }
    if ($s -match '^(0+|1234567890|To be filled.*|Default string|System Serial Number|Not Specified|None|N/A|Chassis Serial Number|O\.?E\.?M\.?|Not Applicable|Invalid)$') { return '' }
    return $s
}

# Numero do AnyDesk (o que se passa para o acesso remoto). Le SO a linha ad.anynet.id do system.conf:
# primeiro o do AnyDesk instalado (ProgramData\AnyDesk, inclusive clientes personalizados ad_*),
# depois o do AnyDesk portatil de cada usuario (AppData\Roaming\AnyDesk), o mais recente primeiro.
# Sem AnyDesk ou sem numero: ''. Nunca abre o service.conf.
function Ler-AnyDesk {
    $arqs = @()
    try {
        $base = Join-Path $env:ProgramData 'AnyDesk'
        if (Test-Path $base) {
            # v1.9: a pasta e um nivel abaixo, sem o -Depth (so existe no PowerShell 5; o Windows 8.1 vem com o 4)
            $achados = @(Get-Item -LiteralPath (Join-Path $base 'system.conf') -ErrorAction SilentlyContinue) +
                @(Get-ChildItem -LiteralPath $base -Directory -ErrorAction SilentlyContinue |
                    ForEach-Object { Get-Item -LiteralPath (Join-Path $_.FullName 'system.conf') -ErrorAction SilentlyContinue })
            $arqs += @($achados | Where-Object { $_ -and -not $_.PSIsContainer } |
                Sort-Object @{ Expression = { $_.DirectoryName -eq $base }; Descending = $true }, @{ Expression = 'LastWriteTime'; Descending = $true })
        }
        $usuarios = @()
        foreach ($u in (Get-ChildItem -Path (Join-Path $env:SystemDrive 'Users') -Directory -ErrorAction SilentlyContinue)) {
            $f = Join-Path $u.FullName 'AppData\Roaming\AnyDesk\system.conf'
            if (Test-Path $f) { $usuarios += Get-Item $f -ErrorAction SilentlyContinue }
        }
        $arqs += @($usuarios | Where-Object { $_ } | Sort-Object LastWriteTime -Descending)
    } catch {}
    foreach ($f in $arqs) {
        try {
            $m = Select-String -Path $f.FullName -Pattern '^\s*ad\.anynet\.id\s*=\s*(\d{6,12})\s*$' -ErrorAction Stop | Select-Object -First 1
            if ($m) { return $m.Matches[0].Groups[1].Value }
        } catch {}
    }
    return ''
}

function Coletar {
    $cs = Ler-Wmi 'Win32_ComputerSystem' | Select-Object -First 1
    $csp = Ler-Wmi 'Win32_ComputerSystemProduct' | Select-Object -First 1
    $bios = Ler-Wmi 'Win32_BIOS' | Select-Object -First 1
    $os = Ler-Wmi 'Win32_OperatingSystem' | Select-Object -First 1
    $cpu = Ler-Wmi 'Win32_Processor' | Select-Object -First 1

    # memoria instalada = soma dos pentes (se o Windows nao informar, usa o total visivel)
    $ram = 0
    foreach ($m in (Ler-Wmi 'Win32_PhysicalMemory')) { $ram += [double]$m.Capacity }
    if ($ram -le 0 -and $cs) { $ram = [double]$cs.TotalPhysicalMemory }

    # rede: o adaptador da rota padrao (menor metrica); sem rota, o primeiro com gateway
    $placas = Ler-Wmi 'Win32_NetworkAdapterConfiguration' 'IPEnabled = TRUE'
    $placa = $null
    try {
        $rota = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction Stop |
            Sort-Object { [int]$_.RouteMetric + [int]$_.InterfaceMetric } | Select-Object -First 1
        if ($rota) { $placa = $placas | Where-Object { $_.InterfaceIndex -eq $rota.ifIndex } | Select-Object -First 1 }
    } catch {}
    if (-not $placa) { $placa = $placas | Where-Object { $_.DefaultIPGateway } | Sort-Object { [int]$_.IPConnectionMetric } | Select-Object -First 1 }
    if (-not $placa) { $placa = $placas | Select-Object -First 1 }
    $ip = ''; $mascara = ''; $gw = ''; $mac = ''; $dns = @()
    if ($placa) {
        $ips = @($placa.IPAddress); $masks = @($placa.IPSubnet)
        for ($i = 0; $i -lt $ips.Count; $i++) {
            if ($ips[$i] -match '^\d+\.\d+\.\d+\.\d+$') { $ip = $ips[$i]; if ($i -lt $masks.Count) { $mascara = $masks[$i] }; break }
        }
        $gw = Txt (@($placa.DefaultIPGateway) | Where-Object { $_ -match '^\d+\.\d+\.\d+\.\d+$' } | Select-Object -First 1)
        $mac = Txt $placa.MACAddress
        $dns = @(@($placa.DNSServerSearchOrder) | Where-Object { $_ } | ForEach-Object { [string]$_ })
    }

    # discos fisicos (sem pendrive/USB); SSD ou HDD quando o Windows informa
    $tipos = @{}
    try { foreach ($f in (Get-PhysicalDisk -ErrorAction Stop)) { $tipos[(Txt $f.FriendlyName)] = (Txt $f.MediaType) } } catch {}
    $discos = @()
    foreach ($d in (Ler-Wmi 'Win32_DiskDrive')) {
        if ((Txt $d.InterfaceType) -eq 'USB' -or (Txt $d.MediaType) -match 'Removable|Remov') { continue }
        $modelo = Txt $d.Model
        $tipo = ''
        if ($tipos.ContainsKey($modelo) -and $tipos[$modelo] -notin @('', 'Unspecified', '0')) { $tipo = $tipos[$modelo] }
        $discos += New-Object PSObject -Property ([ordered]@{
            modelo = $modelo; tamanho_gb = [math]::Round([double]$d.Size / 1GB, 0); tipo = $tipo; interface = Txt $d.InterfaceType })
    }

    # versao do Windows (ex. 23H2) e build completo
    $versao = ''; $build = Txt $os.BuildNumber
    try {
        $cv = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion' -ErrorAction Stop
        $versao = Txt $cv.DisplayVersion
        if (-not $versao) { $versao = Txt $cv.ReleaseId }
        if ($null -ne $cv.UBR) { $build = "$build.$($cv.UBR)" }
    } catch {}

    # identificador unico do PC: UUID da placa-mae; sem UUID valido, numero de serie; por ultimo, o MAC
    $uuid = (Txt $csp.UUID).ToUpper()
    if ($uuid -notmatch '^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$' -or $uuid -match '^(0{8}-0{4}-0{4}-0{4}-0{12}|F{8}-F{4}-F{4}-F{4}-F{12})$') { $uuid = '' }
    $serie = Serie-Valida $bios.SerialNumber
    if (-not $serie) { $serie = Serie-Valida $csp.IdentifyingNumber }
    if ($uuid) { $maquina = 'UUID:' + $uuid }
    elseif ($serie) { $maquina = 'SN:' + ($serie -replace '[^A-Za-z0-9._-]', '') }
    else { $maquina = 'MAC:' + (($mac -replace '[^0-9A-Fa-f]', '').ToUpper()) }

    $instalacao = ''
    if (Test-Path $ArqInstalacao) { $instalacao = Txt (Get-Content $ArqInstalacao -TotalCount 1) }
    if ([Environment]::Is64BitOperatingSystem) { $arq = '64 bits' } else { $arq = '32 bits' }

    return [ordered]@{
        maquina = $maquina; instalacao = $instalacao; agente_versao = $AgenteVersao
        hostname = $env:COMPUTERNAME; dominio = Txt $cs.Domain; usuario = Txt $cs.UserName
        so = Txt $os.Caption; versao = $versao; build = $build; arquitetura = $arq
        fabricante = Txt $cs.Manufacturer; modelo = Txt $cs.Model; serie = $serie; uuid = $uuid
        cpu = Txt $cpu.Name; nucleos = [int]$cpu.NumberOfCores; threads = [int]$cpu.NumberOfLogicalProcessors
        ram_gb = [math]::Round($ram / 1GB, 1)
        ip = $ip; mascara = Txt $mascara; gateway = $gw; mac = $mac; dns = $dns
        anydesk = Ler-AnyDesk
        discos = $discos
    }
}

# ------------------------------------------------------------------------------- monitoramento (v1.1)
# Espaco de cada unidade local (C:, D:...). SSD ou HD pelo disco fisico onde a unidade esta.
function Coletar-Volumes {
    $fis = @{}
    try { foreach ($f in (Get-PhysicalDisk -ErrorAction Stop)) { $fis[[string]$f.DeviceId] = $f } } catch {}
    $porLetra = @{}
    try {
        foreach ($p in (Get-Partition -ErrorAction Stop | Where-Object { $_.DriveLetter })) {
            $porLetra[([string]$p.DriveLetter).ToUpper() + ':'] = $fis[[string]$p.DiskNumber]
        }
    } catch {}
    $r = @()
    foreach ($v in (Ler-Wmi 'Win32_LogicalDisk' 'DriveType = 3')) {
        if (-not $v.Size -or [double]$v.Size -le 0) { continue }
        $letra = (Txt $v.DeviceID).ToUpper()
        $f = $porLetra[$letra]
        $tipo = ''; $modelo = ''; $bus = ''
        if ($f) {
            $tipo = Txt $f.MediaType; $bus = Txt $f.BusType; $modelo = Txt $f.FriendlyName
            if ($tipo -notin @('SSD', 'HDD')) { if ($bus -eq 'NVMe') { $tipo = 'SSD' } else { $tipo = '' } }
        }
        $r += New-Object PSObject -Property ([ordered]@{
            letra = $letra; rotulo = Txt $v.VolumeName; sistema = Txt $v.FileSystem
            total_gb = [math]::Round([double]$v.Size / 1GB, 2); livre_gb = [math]::Round([double]$v.FreeSpace / 1GB, 2)
            tipo = $tipo; modelo = $modelo; barramento = $bus })
    }
    return $r
}

# Memoria RAM: total e disponivel agora
function Coletar-Memoria {
    $os = Ler-Wmi 'Win32_OperatingSystem' | Select-Object -First 1
    if (-not $os) { return $null }
    return [ordered]@{ total_mb = [math]::Round([double]$os.TotalVisibleMemorySize / 1024)
                       livre_mb = [math]::Round([double]$os.FreePhysicalMemory / 1024) }
}

# Os processos que mais usam memoria, somados por nome (ex. 30 processos do Chrome = 1 linha).
# So nome, descricao do programa e memoria: nao le titulo de janela nem quem esta usando.
function Coletar-Processos([int]$Quantos = 15) {
    $grupos = @{}
    foreach ($p in @(Get-Process -ErrorAction SilentlyContinue)) {
        if ($p.Id -eq 0) { continue }
        $n = $p.ProcessName
        if (-not $grupos.ContainsKey($n)) { $grupos[$n] = @{ mb = 0.0; qtd = 0; id = $p.Id } }
        $grupos[$n].mb += $p.WorkingSet64 / 1MB
        $grupos[$n].qtd += 1
    }
    $r = @()
    foreach ($g in ($grupos.GetEnumerator() | Sort-Object { $_.Value.mb } -Descending | Select-Object -First $Quantos)) {
        $desc = ''
        try {
            $caminho = (Get-Process -Id $g.Value.id -ErrorAction Stop).Path
            if ($caminho) { $desc = Txt ([Diagnostics.FileVersionInfo]::GetVersionInfo($caminho).FileDescription) }
        } catch {}
        $r += New-Object PSObject -Property ([ordered]@{
            nome = $g.Key; descricao = $desc; qtd = $g.Value.qtd; ram_mb = [math]::Round($g.Value.mb) })
    }
    return $r
}

# v1.6: como o painel pode pedir para desinstalar sem ninguem no PC: 'msi' (msiexec /x silencioso),
# 'silencioso' (o programa informa o proprio comando silencioso) ou '' (so desinstala com janela).
$ReCodigoMsi = '^\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}$'
function Modo-Remover($k) {
    if ($k.PSChildName -match $ReCodigoMsi -and $k.WindowsInstaller -eq 1) { return 'msi' }
    if (Txt $k.QuietUninstallString) { return 'silencioso' }
    return ''
}

# Programas instalados: o que aparece em "Aplicativos instalados" (registro Uninstall), sem
# componentes do Windows e sem atualizacoes (KB).
function Ler-Desinstalar([string]$Chave, [string]$Escopo) {
    $r = @()
    foreach ($k in @(Get-ItemProperty -Path $Chave -ErrorAction SilentlyContinue)) {
        $nome = Txt $k.DisplayName
        if (-not $nome -or $k.SystemComponent -eq 1 -or $k.ParentKeyName) { continue }
        if ((Txt $k.ReleaseType) -match 'Update|Hotfix' -or $nome -match '^(Security Update|Update|Hotfix) for |\(KB\d{6,}\)') { continue }
        $data = ''
        if ((Txt $k.InstallDate) -match '^(\d{4})(\d{2})(\d{2})$') { $data = "$($Matches[1])-$($Matches[2])-$($Matches[3])" }
        $r += New-Object PSObject -Property ([ordered]@{
            nome = $nome; versao = Txt $k.DisplayVersion; fabricante = Txt $k.Publisher; instalado_em = $data; escopo = $Escopo
            remover = $(if ($Escopo -eq 'maquina') { Modo-Remover $k } else { '' }) })
    }
    return $r
}

function Coletar-Apps {
    $base = 'Microsoft\Windows\CurrentVersion\Uninstall\*'
    $lista = @()
    $lista += Ler-Desinstalar "HKLM:\SOFTWARE\$base" 'maquina'
    $lista += Ler-Desinstalar "HKLM:\SOFTWARE\WOW6432Node\$base" 'maquina'
    # Programas instalados so para um usuario (Teams, Zoom...): le os perfis abertos agora e guarda a
    # ultima lista de cada perfil, para o programa nao "sumir" quando a pessoa sai e "voltar" quando entra.
    $cache = @{}
    try {
        if (Test-Path $ArqAppsUsuarios) {
            (Get-Content $ArqAppsUsuarios -Raw | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $cache[$_.Name] = @($_.Value) }
        }
    } catch { $cache = @{} }
    foreach ($h in @(Get-ChildItem 'Registry::HKEY_USERS' -ErrorAction SilentlyContinue)) {
        $sid = $h.PSChildName
        if ($sid -match '^S-1-5-21-[\d-]+$') { $cache[$sid] = @(Ler-Desinstalar "Registry::HKEY_USERS\$sid\Software\$base" 'usuario') }
    }
    $perfis = @{}
    try { Get-ChildItem 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList' -ErrorAction Stop | ForEach-Object { $perfis[$_.PSChildName] = 1 } } catch {}
    foreach ($sid in @($cache.Keys)) { if ($perfis.Count -and -not $perfis.ContainsKey($sid)) { $cache.Remove($sid) } }  # perfil apagado
    try { if (Test-Path $Pasta) { ConvertTo-Json -InputObject $cache -Depth 4 -Compress | Set-Content $ArqAppsUsuarios -Encoding UTF8 } } catch {}
    foreach ($sid in @($cache.Keys)) { $lista += $cache[$sid] }
    # um item por nome+versao (o mesmo programa pode estar em 32 e 64 bits ou em dois perfis)
    $vistos = @{}; $r = @()
    foreach ($a in ($lista | Sort-Object { $_.nome }, { $_.versao })) {
        $k = ($a.nome + '|' + $a.versao).ToLowerInvariant()
        if ($vistos.ContainsKey($k)) { continue }
        $vistos[$k] = 1
        $r += New-Object PSObject -Property ([ordered]@{
            nome = $a.nome; versao = $a.versao; fabricante = $a.fabricante; instalado_em = $a.instalado_em; escopo = $a.escopo
            remover = $(if ($a.escopo -eq 'maquina') { Txt $a.remover } else { '' }) })
    }
    return $r
}

# ------------------------------------------------------------------------------- consumo de rede (v1.4)
# Bytes recebidos/enviados pela placa da rota padrao (contadores do Windows, acumulados desde que a placa
# ligou). A cada execucao (5 min) soma o trecho desde a execucao anterior; o envio leva o total do periodo
# e o maior trecho (pico). Contador que voltou (reinicio, outra placa) ou intervalo fora do normal: o
# trecho e descartado, nunca inventado.
function Ler-Contadores-Rede {
    if (Get-Command Get-NetRoute -ErrorAction SilentlyContinue) { return Ler-Contadores-Rede-Win8 }
    return Ler-Contadores-Rede-Win7
}

function Ler-Contadores-Rede-Win8 {
    try {
        $rota = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction Stop |
            Sort-Object { [int]$_.RouteMetric + [int]$_.InterfaceMetric } | Select-Object -First 1
        if (-not $rota) { return $null }
        # CIM direto (~0,2 s) em vez de Get-NetAdapter (~1 s para carregar o modulo a cada execucao)
        $ad = Get-CimInstance -Namespace root/StandardCimv2 -ClassName MSFT_NetAdapter -Filter "InterfaceIndex=$([int]$rota.ifIndex)" -ErrorAction Stop | Select-Object -First 1
        if (-not $ad) { return $null }
        $nome = ([string]$ad.Name).Replace("'", "''")
        $s = Get-CimInstance -Namespace root/StandardCimv2 -ClassName MSFT_NetAdapterStatisticsSettingData -Filter "Name='$nome'" -ErrorAction Stop | Select-Object -First 1
        if (-not $s) { return $null }
        return @{ placa = (Txt $ad.InterfaceDescription); rx = [double]$s.ReceivedBytes; tx = [double]$s.SentBytes; ts = Get-Date }
    } catch { return $null }
}

# v1.7 (Windows 7, sem Get-NetRoute/MSFT_NetAdapter): a placa e a do gateway de menor metrica (WMI) e os
# bytes vem do .NET. No Windows 7 esse contador e de 32 bits: volta a zero a cada 4 GB e o trecho em que
# voltou e descartado pela regra de sempre (nunca inventado).
function Ler-Contadores-Rede-Win7 {
    try {
        $cfg = @(Ler-Wmi 'Win32_NetworkAdapterConfiguration' 'IPEnabled = TRUE' | Where-Object { $_.DefaultIPGateway } |
            Sort-Object { [int]$_.IPConnectionMetric }) | Select-Object -First 1
        if (-not $cfg) { return $null }
        foreach ($ni in [Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
            $p4 = $null
            try { $p4 = $ni.GetIPProperties().GetIPv4Properties() } catch {}
            if ($p4 -and [int]$p4.Index -eq [int]$cfg.InterfaceIndex) {
                $s = $ni.GetIPv4Statistics()
                return @{ placa = (Txt $ni.Description); rx = [double]$s.BytesReceived; tx = [double]$s.BytesSent; ts = Get-Date }
            }
        }
    } catch {}
    return $null
}

function Amostrar-Rede($est) {
    $c = Ler-Contadores-Rede
    if (-not $c) { return }
    try {
        if ($est.rede_ts -and $est.rede_placa -eq $c.placa) {
            $antes = [datetime]::Parse([string]$est.rede_ts, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::RoundtripKind)
            $seg = ($c.ts - $antes).TotalSeconds
            if ($seg -ge 0 -and $seg -lt 30) { return }   # segunda execucao seguida (ex. apos reiniciar servico): mantem a base
            $drx = $c.rx - [double]$est.rede_rx; $dtx = $c.tx - [double]$est.rede_tx
            if ($seg -ge 30 -and $seg -le 1200 -and $drx -ge 0 -and $dtx -ge 0) {
                $est.acc_rx = [double]$est.acc_rx + $drx; $est.acc_tx = [double]$est.acc_tx + $dtx
                $est.acc_seg = [double]$est.acc_seg + $seg
                $est.pico_rx = [math]::Max([double]$est.pico_rx, $drx * 8 / 1e6 / $seg)
                $est.pico_tx = [math]::Max([double]$est.pico_tx, $dtx * 8 / 1e6 / $seg)
            }
        }
    } catch {}
    $est.rede_placa = $c.placa; $est.rede_rx = $c.rx; $est.rede_tx = $c.tx; $est.rede_ts = $c.ts.ToString('o')
}

# Servicos da lista do painel (o servidor manda a lista em toda resposta). Nome exato, sem curingas.
$ReServico = '^[A-Za-z0-9_.$\- ]{1,80}$'

# v1.7: o .NET antigo (Windows 7 sem .NET 4.6.1+) nao tem StartType: le do WMI (Win32_Service.StartMode)
$script:ModosWmi = $null
function Tipo-Inicio($s) {
    $t = [string]$s.StartType
    if ($t) { return $t }
    if ($null -eq $script:ModosWmi) {
        $script:ModosWmi = @{}
        foreach ($w in (Ler-Wmi 'Win32_Service')) { $script:ModosWmi[([string]$w.Name).ToLower()] = [string]$w.StartMode }
    }
    $m = $script:ModosWmi[([string]$s.ServiceName).ToLower()]
    switch ($m) { 'Auto' { return 'Automatic' } 'Unknown' { return '' } default { return [string]$m } }
}

function Coletar-Servicos($Nomes) {
    $lista = @(@($Nomes) | Where-Object { $_ -and ([string]$_) -match $ReServico })
    $r = @()
    if (-not $lista.Count) { return ,$r }
    $todos = @{}
    foreach ($s in @(Get-Service -ErrorAction SilentlyContinue)) { $todos[$s.ServiceName.ToLower()] = $s }
    foreach ($n in $lista) {
        $s = $todos[([string]$n).ToLower()]
        if ($s) { $r += [ordered]@{ nome = $s.ServiceName; exibicao = (Txt $s.DisplayName); status = [string]$s.Status; inicio = (Tipo-Inicio $s) } }
        else { $r += [ordered]@{ nome = [string]$n; exibicao = ''; status = 'NaoExiste'; inicio = '' } }
    }
    return ,$r
}

# Para e liga de novo (60 s para cada passo). Servicos que dependem dele e estavam rodando sao religados.
function Reiniciar-Servico([string]$Nome) {
    $s = Get-Service -Name $Nome -ErrorAction Stop
    if ((Tipo-Inicio $s) -eq 'Disabled') { throw 'servico desativado (tipo de inicio Desativado); nada feito' }
    $dep = @($s.DependentServices | Where-Object { $_.Status -eq 'Running' })
    $t = [TimeSpan]::FromSeconds(60)
    $antes = [string]$s.Status
    if ($s.Status -ne 'Stopped') {
        if ($s.Status -ne 'StopPending') { $s.Stop() }
        $s.WaitForStatus('Stopped', $t)
    }
    $s.Start()
    $s.WaitForStatus('Running', $t)
    $falhou = @()
    foreach ($d in $dep) {
        try { $d.Refresh(); if ($d.Status -eq 'Stopped') { $d.Start(); $d.WaitForStatus('Running', $t) } } catch { $falhou += $d.ServiceName }
    }
    $msg = "reiniciado (estava $antes, agora Running)"
    if ($dep.Count) { $msg += "; dependentes religados: $(@($dep | ForEach-Object { $_.ServiceName }) -join ', ')" }
    if ($falhou.Count) { $msg += "; NAO voltaram: $($falhou -join ', ')" }
    return $msg
}

# v1.6: desinstala um programa quando o painel pede (o painel so pede para programa NEGADO neste PC).
# O servidor manda so NOME e VERSAO: o comando sai do registro deste PC, nunca do servidor.
#   MSI: msiexec /x {codigo} /qn /norestart; senao o QuietUninstallString do proprio programa.
#   Sem modo silencioso ou instalado so para um usuario: nada feito. NUNCA reinicia o PC.
# Prazo de 4 min (a tarefa agendada tem limite de 10 min por execucao): passou, encerra o desinstalador.
$PrazoDesinstalarSeg = 240
function Achar-Programa([string]$Nome, [string]$Versao) {
    $base = 'Microsoft\Windows\CurrentVersion\Uninstall\*'
    foreach ($ch in @("HKLM:\SOFTWARE\$base", "HKLM:\SOFTWARE\WOW6432Node\$base")) {
        foreach ($k in @(Get-ItemProperty -Path $ch -ErrorAction SilentlyContinue)) {
            if ($k.SystemComponent -eq 1 -or $k.ParentKeyName) { continue }
            if ((Txt $k.DisplayName) -eq $Nome -and (Txt $k.DisplayVersion) -eq $Versao) { return $k }
        }
    }
    return $null
}

function Desinstalar-Programa([string]$Nome, [string]$Versao) {
    $k = Achar-Programa $Nome $Versao
    if (-not $k) { throw "'$Nome $Versao' nao esta entre os programas instalados para todos os usuarios deste PC; nada feito" }
    $modo = Modo-Remover $k
    if ($modo -eq 'msi') {
        $exe = "$env:SystemRoot\System32\msiexec.exe"; $arg = "/x $($k.PSChildName) /qn /norestart"
    } elseif ($modo -eq 'silencioso') {
        $q = Txt $k.QuietUninstallString
        if ($q -match '^"([^"]+)"\s*(.*)$') { $exe = $Matches[1]; $arg = $Matches[2] }
        elseif ($q -match '^(.+?\.exe)(\s+(.*))?$') { $exe = $Matches[1]; $arg = [string]$Matches[3] }
        else { throw "comando de desinstalacao silenciosa nao reconhecido ($q); nada feito" }
        if ($exe -match '(?i)(^|\\)msiexec(\.exe)?$' -and $arg -notmatch '(?i)/norestart') { $arg = "$arg /norestart".Trim() }
    } else { throw 'este programa nao tem desinstalacao silenciosa: precisa desinstalar no PC; nada feito' }
    $p = if ($arg) { Start-Process -FilePath $exe -ArgumentList $arg -PassThru -WindowStyle Hidden }
         else { Start-Process -FilePath $exe -PassThru -WindowStyle Hidden }
    $null = $p.Handle   # sem isso o PowerShell 5.1 pode perder o codigo de saida
    if (-not $p.WaitForExit($PrazoDesinstalarSeg * 1000)) {
        & taskkill.exe /PID $p.Id /T /F *> $null
        throw "($modo) o desinstalador nao terminou em $([int]($PrazoDesinstalarSeg / 60)) min (provavelmente esperando uma janela) e foi encerrado; confira no PC"
    }
    $cod = $p.ExitCode
    $reiniciar = $cod -eq 3010 -or $cod -eq 1641
    if ($cod -ne 0 -and $cod -ne 1605 -and -not $reiniciar) { throw "($modo) o desinstalador terminou com o codigo $cod; confira no PC" }
    # alguns desinstaladores seguem rodando depois de devolver o codigo: espera ate 60 s o programa sair da lista
    $fim = (Get-Date).AddSeconds(60)
    while ((Achar-Programa $Nome $Versao) -and (Get-Date) -lt $fim) { Start-Sleep -Seconds 5 }
    $ainda = [bool](Achar-Programa $Nome $Versao)
    if ($reiniciar) { return "($modo) desinstalado; falta reiniciar o PC para concluir (codigo $cod; o agente nao reinicia)" }
    if ($ainda) { throw "($modo) o desinstalador terminou (codigo $cod), mas o programa continua na lista do Windows; confira no PC" }
    if ($cod -eq 1605) { return "($modo) ja nao estava instalado (codigo 1605); saiu da lista" }
    return "($modo) desinstalado (codigo 0)"
}

function Executar-Comandos($r) {
    $est = Ler-Estado
    $permitidos = @{}
    foreach ($n in @($r.servicos)) { if ($n) { $permitidos[([string]$n).ToLower()] = $true } }
    $res = @(@($est.resultados) | Where-Object { $_ })
    $desinstalou = $false
    foreach ($c in @($r.comandos)) {
        if (-not $c) { continue }
        $tipo = [string]$c.tipo
        $ok = $false
        $desc = "comando '$tipo'"
        try {
            if ($tipo -eq 'reiniciar') {
                $nome = [string]$c.servico
                $desc = "reiniciar o servico '$nome'"
                if ($nome -notmatch $ReServico -or -not $permitidos.ContainsKey($nome.ToLower())) { throw "servico '$nome' fora da lista de servicos monitorados; nada feito" }
                $msg = Reiniciar-Servico $nome
            } elseif ($tipo -eq 'renomear') {
                $desc = "renomear o PC para '$([string]$c.nome)'"
                $msg = Renomear-PC ([string]$c.nome)
            } elseif ($tipo -eq 'reiniciar_pc') {
                # v1.8: guarda a hora; Verificar-Reinicio dispara na hora e manda o resultado depois que o PC voltar
                $quando = [string]$c.quando
                if ($quando -notmatch '^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$') { throw "hora invalida '$quando'; nada feito" }
                if ($est.reinicio -and $est.reinicio.id -and [int]$est.reinicio.id -ne [int]$c.id) {
                    $res += [ordered]@{ id = [int]$est.reinicio.id; ok = $false; mensagem = 'substituido por um reinicio pedido depois; nada feito' }
                }
                $est.reinicio = [ordered]@{ id = [int]$c.id; quando = $quando; disparado = '' }
                Escrever-Log "Pedido $($c.id) do painel: reiniciar o PC as $quando (aviso de 10 min ao usuario)"
                continue
            } elseif ($tipo -eq 'desinstalar_programa') {
                $desc = "desinstalar '$([string]$c.nome) $([string]$c.versao)'"
                if ($desinstalou) { throw 'uma desinstalacao por execucao do agente; peca de novo; nada feito' }
                $desinstalou = $true
                # resultado provisorio: se a tarefa for encerrada no meio, ele vai ao painel na proxima execucao
                $est.resultados = @($res + [ordered]@{ id = [int]$c.id; ok = $false
                    mensagem = 'o agente foi encerrado durante a desinstalacao (desligou o PC?); confira no PC' })
                Gravar-Estado $est
                $msg = Desinstalar-Programa ([string]$c.nome) ([string]$c.versao)
            } else { throw "comando desconhecido '$tipo'; nada feito" }
            $ok = $true
        } catch { $msg = $_.Exception.Message }
        Escrever-Log "Pedido $($c.id) do painel: $($desc): $(if ($ok) { 'ok' } else { 'ERRO' }) - $msg"
        $res += [ordered]@{ id = [int]$c.id; ok = $ok; mensagem = (Txt $msg) }
    }
    $est.resultados = $res
    Gravar-Estado $est
}

# v1.8: renomear o PC. Mesma regra de nome do servidor. Nao reinicia: o nome novo vale depois do proximo reinicio.
$ReNomeWindows = '^(?!\d+$)(?!-)[A-Za-z0-9-]{1,15}(?<!-)$'
function Renomear-PC([string]$Novo) {
    if ($Novo -notmatch $ReNomeWindows) { throw "nome invalido '$Novo'; nada feito" }
    $atual = $env:COMPUTERNAME
    $pendente = ''
    try { $pendente = [string](Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\ComputerName\ComputerName' -ErrorAction Stop).ComputerName } catch {}
    if ($pendente -and $pendente -ieq $Novo) {
        if ($atual -ieq $Novo) { return "o PC ja se chama $Novo; nada feito" }
        return "o PC ja estava renomeado para $Novo; o nome novo vale depois de reiniciar o PC"
    }
    Rename-Computer -NewName $Novo -Force -ErrorAction Stop -WarningAction SilentlyContinue
    return "renomeado de $atual para $Novo; o nome novo vale depois de reiniciar o PC"
}

# v1.8: reinicio agendado pelo painel. Roda a cada execucao (5 min): na hora marcada manda o aviso do Windows ao
# usuario e o PC reinicia 10 min depois. O resultado vai ao painel quando o PC volta (ou se der errado).
$AvisoReinicioSeg = 600
$MsgReinicio = 'A TI da Supertex vai reiniciar este computador em 10 minutos. Salve seus trabalhos e feche os programas.'
$FmtHora = 'yyyy-MM-dd HH:mm:ss'
function Hora-Boot {
    $os = @(Ler-Wmi 'Win32_OperatingSystem') | Select-Object -First 1
    if (-not $os) { return $null }
    $b = $os.LastBootUpTime
    if ($b -is [datetime]) { return $b }
    try { return [Management.ManagementDateTimeConverter]::ToDateTime([string]$b) } catch { return $null }
}

function Disparar-Reinicio {
    $ErrorActionPreference = 'Continue'
    & shutdown.exe /r /t $AvisoReinicioSeg /c $MsgReinicio *> $null
    return $LASTEXITCODE
}

function Verificar-Reinicio {
    $est = Ler-Estado
    $r = $est.reinicio
    if (-not $r -or -not $r.id) { return }
    $inv = [Globalization.CultureInfo]::InvariantCulture
    $agora = Get-Date
    $fim = $null
    try {
        $quando = [datetime]::ParseExact([string]$r.quando, $FmtHora, $inv)
        $boot = Hora-Boot
        if ($r.disparado) {
            $disp = [datetime]::ParseExact([string]$r.disparado, $FmtHora, $inv)
            if ($boot -and $boot -gt $disp) {
                $fim = @($true, "reiniciado: aviso ao usuario as $($disp.ToString('dd/MM HH:mm')) e o PC ligou de novo as $($boot.ToString('dd/MM HH:mm'))")
            } elseif (($agora - $disp).TotalMinutes -gt 40) {
                $fim = @($false, "o reinicio foi disparado as $($disp.ToString('dd/MM HH:mm')), mas o PC nao reiniciou (cancelado no PC com shutdown /a?)")
            }
        } elseif ($agora -ge $quando) {
            if ($boot -and $boot -ge $quando) {
                $fim = @($true, "o PC foi ligado depois da hora marcada (ligou as $($boot.ToString('dd/MM HH:mm'))); nao precisou reiniciar de novo")
            } else {
                $cod = Disparar-Reinicio
                if ($cod -eq 0 -or $cod -eq 1190) {   # 1190: o Windows ja tinha um desligamento marcado
                    $est.reinicio = [ordered]@{ id = [int]$r.id; quando = [string]$r.quando; disparado = $agora.ToString($FmtHora) }
                    Escrever-Log ("Pedido $($r.id) do painel: reinicio do PC disparado (aviso de 10 min ao usuario)" + $(if ($cod -eq 1190) { '; o Windows ja tinha outro desligamento marcado' } else { '' }))
                } else {
                    $fim = @($false, "o Windows recusou o reinicio (shutdown terminou com o codigo $cod)")
                }
            }
        }
    } catch { $fim = @($false, "erro ao conferir o reinicio: $($_.Exception.Message)") }
    if ($fim) {
        $est.resultados = @(@(@($est.resultados) | Where-Object { $_ }) + [ordered]@{ id = [int]$r.id; ok = [bool]$fim[0]; mensagem = (Txt $fim[1]) })
        $est.reinicio = ''
        Escrever-Log "Pedido $($r.id) do painel: reinicio do PC: $(if ($fim[0]) { 'ok' } else { 'ERRO' }) - $($fim[1])"
    }
    Gravar-Estado $est
}

function Hash-Texto([string]$Texto) {
    $sha = [Security.Cryptography.SHA256]::Create()
    return [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Texto))).Replace('-', '')
}

# HTTPS so com o certificado do servidor da TI (confere a impressao digital SHA-256)
function Preparar-Https {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    if (-not ('SupertexPinoCertificado' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
public static class SupertexPinoCertificado {
    public static string Esperado = "";
    public static bool Validar(object remetente, X509Certificate cert, X509Chain cadeia, SslPolicyErrors erros) {
        if (cert == null || String.IsNullOrEmpty(Esperado)) return false;
        using (SHA256 h = SHA256.Create()) {
            string hex = BitConverter.ToString(h.ComputeHash(cert.GetRawCertData())).Replace("-", "");
            return String.Equals(hex, Esperado, StringComparison.OrdinalIgnoreCase);
        }
    }
}
'@
    }
    [SupertexPinoCertificado]::Esperado = $Pino
    [Net.ServicePointManager]::ServerCertificateValidationCallback = [Delegate]::CreateDelegate(
        [Net.Security.RemoteCertificateValidationCallback], [SupertexPinoCertificado].GetMethod('Validar'))
}

function Enviar([string]$Json) {
    Preparar-Https
    $corpo = [Text.Encoding]::UTF8.GetBytes($Json)
    return Invoke-RestMethod -Method Post -Uri "$Servidor/api/agente/inventario" -Body $corpo `
        -ContentType 'application/json; charset=utf-8' -Headers @{ 'X-Chave-Agente' = $Chave; 'X-Agente-Servidor' = $Servidor } -TimeoutSec 30 -UseBasicParsing
}

function Ler-Estado {
    $e = [ordered]@{ hash = ''; ultimo_ok = ''; falhas = 0; apps_hash = ''; intervalo = $IntervaloPadraoMin; forcar = $false
                     atualizacao = ''; recusada_versao = ''; recusada_ate = ''
                     rede_placa = ''; rede_rx = 0; rede_tx = 0; rede_ts = ''; acc_rx = 0; acc_tx = 0; acc_seg = 0
                     pico_rx = 0; pico_tx = 0; servicos = @(); resultados = @(); reinicio = '' }
    try {
        if (Test-Path $ArqEstado) {
            $j = Get-Content $ArqEstado -Raw | ConvertFrom-Json
            foreach ($k in @($e.Keys)) { if ($null -ne $j.$k) { $e[$k] = $j.$k } }
        }
    } catch {}
    return $e
}

function Gravar-Estado($e) {
    (New-Object PSObject -Property $e) | ConvertTo-Json -Depth 4 | Set-Content -Path $ArqEstado -Encoding UTF8
}

function Remover-Agente([string]$Motivo) {
    Escrever-Log "Desinstalando: $Motivo"
    $ErrorActionPreference = 'Continue'  # um passo que falhar nao pode impedir os outros
    try { Unregister-ScheduledTask -TaskName $TarefaNome -TaskPath $TarefaPasta -Confirm:$false -ErrorAction Stop } catch {
        try { & schtasks.exe /Delete /TN "$TarefaPasta$TarefaNome" /F *> $null } catch {}
    }
    # apaga a pasta alguns segundos depois (este script ainda esta rodando)
    Start-Process -FilePath "$env:SystemRoot\System32\cmd.exe" -WindowStyle Hidden `
        -ArgumentList "/c timeout /t 5 /nobreak >nul & rmdir /s /q `"$Pasta`""
}

function Executar-Coleta([bool]$Forcar) {
    $est = Ler-Estado
    Amostrar-Rede $est   # a cada execucao (5 min), mesmo quando nao vai enviar
    $dados = Coletar
    $dados.atualizacao = [string]$est.atualizacao   # resultado da ultima atualizacao automatica (aparece no painel)
    $servicos = Coletar-Servicos $est.servicos
    # servico que mudou de situacao muda o hash: envia nesta execucao, sem esperar os 15 min
    $hash = Hash-Texto (($dados | ConvertTo-Json -Depth 5 -Compress) + (ConvertTo-Json -InputObject $servicos -Depth 3 -Compress))
    $resultados = @(@($est.resultados) | Where-Object { $_ })
    $intervalo = [math]::Max(5, [math]::Min(1440, [int]$est.intervalo))
    $vencido = $true
    if ($est.ultimo_ok) { try { $vencido = ((Get-Date) - [datetime]$est.ultimo_ok).TotalMinutes -ge ($intervalo - 1) } catch {} }
    # primeira execucao depois de ligar o Windows: sempre fala com o servidor (e confere a versao publicada)
    $ligouAgora = $false
    try {
        $boot = (Get-CimInstance Win32_OperatingSystem -ErrorAction Stop).LastBootUpTime
        if ($boot -is [datetime] -and $est.ultimo_ok) { $ligouAgora = [datetime]$est.ultimo_ok -lt $boot }
    } catch {}
    if (-not $Forcar -and -not $est.forcar -and -not $ligouAgora -and $est.hash -eq $hash -and -not $vencido -and [int]$est.falhas -eq 0 -and -not $resultados.Count) {
        Gravar-Estado $est   # guarda a amostra de rede
        return $null
    }

    # disco, memoria e processos vao em todo envio; a lista de programas so quando mudou (ou o servidor pediu)
    $apps = @(Coletar-Apps)
    $appsHash = Hash-Texto (ConvertTo-Json -InputObject $apps -Depth 4 -Compress)
    $mon = [ordered]@{ volumes = @(Coletar-Volumes); memoria = Coletar-Memoria; processos = @(Coletar-Processos)
                       apps_hash = $appsHash; apps_qtd = $apps.Count }
    if ($appsHash -ne $est.apps_hash) { $mon.apps = $apps }
    if ([double]$est.acc_seg -gt 0) {
        $mon.rede = [ordered]@{ placa = $est.rede_placa; segundos = [math]::Round([double]$est.acc_seg)
                                rx_bytes = [double]$est.acc_rx; tx_bytes = [double]$est.acc_tx
                                rx_pico_mbps = [math]::Round([double]$est.pico_rx, 3); tx_pico_mbps = [math]::Round([double]$est.pico_tx, 3) }
    }
    $mon.servicos = $servicos
    $dados.monitoramento = $mon
    if ($resultados.Count) { $dados.comandos_resultado = $resultados }
    if ($script:SemComandos) { $dados.sem_comandos = $true }   # v1.6: segunda ida da mesma execucao: sem pedido novo
    $json = $dados | ConvertTo-Json -Depth 6 -Compress
    try {
        $r = Enviar $json
    } catch {
        $est.falhas = [int]$est.falhas + 1
        Gravar-Estado $est
        $msg = $_.Exception.Message
        if ($_.Exception.InnerException) { $msg += ' / ' + $_.Exception.InnerException.Message }
        Escrever-Log "Erro ao enviar para $Servidor (tentativa $($est.falhas); tenta de novo na proxima execucao): $msg"
        $script:ErroRegistrado = $true
        throw
    }
    $falhasAntes = [int]$est.falhas
    $hashAntes = $est.hash
    $est.hash = $hash; $est.ultimo_ok = Get-Date -Format 's'; $est.falhas = 0; $est.forcar = $false
    $est.acc_rx = 0; $est.acc_tx = 0; $est.acc_seg = 0; $est.pico_rx = 0; $est.pico_tx = 0   # periodo de rede entregue
    if ($mon.Contains('apps')) {
        $est.apps_hash = $appsHash
        Escrever-Log "Lista de programas instalados enviada ($($apps.Count) programas)."
    }
    if ($r.pedir_apps) { $est.apps_hash = ''; $est.forcar = $true }  # o servidor nao tem a lista: manda na proxima
    if ($r.intervalo_min) { $est.intervalo = [int]$r.intervalo_min }
    if ($resultados.Count) { $est.resultados = @() }   # resultados entregues ao painel
    $script:ListaMudou = $false
    if ($r.PSObject.Properties.Name -contains 'servicos') {
        $nova = @(@($r.servicos) | Where-Object { $_ } | ForEach-Object { [string]$_ })
        if (($nova -join '|') -ne (@($est.servicos) -join '|')) {
            $est.servicos = $nova
            $script:ListaMudou = $true
            Escrever-Log "Lista de servicos monitorados: $(if ($nova.Count) { $nova -join ', ' } else { '(vazia)' })."
        }
    }
    Gravar-Estado $est
    if ($falhasAntes -gt 0) { Escrever-Log "Envio voltou a funcionar depois de $falhasAntes falha(s)." }
    if ($hashAntes -ne $hash) {
        $onde = if ($r.filial) { "filial $($r.filial)" } else { "gateway $($dados.gateway) ainda sem filial no painel" }
        Escrever-Log "Enviado: $($dados.hostname) $($dados.ip) usuario '$($dados.usuario)' ($onde)."
    }
    if ($r.acao -eq 'desinstalar') { Remover-Agente 'pedido pelo painel do Monitor de Filiais' }
    return $r
}

# ------------------------------------------------------------------------------- atualizacao automatica
function Hash-Arquivo([string]$Arq) { return (Get-FileHash -Path $Arq -Algorithm SHA256).Hash }

function Marcar-Recusa([string]$Versao, [int]$Horas, [string]$Motivo) {
    $est = Ler-Estado
    $est.recusada_versao = $Versao
    $est.recusada_ate = (Get-Date).AddHours($Horas).ToString('s')
    $est.atualizacao = "$AgenteVersao -> $Versao falhou em $(Get-Date -Format 'yyyy-MM-dd HH:mm'): $Motivo"
    $est.forcar = $true   # o painel fica sabendo no proximo envio
    Gravar-Estado $est
    Escrever-Log "Atualizacao para $Versao NAO feita: $Motivo. Continua na versao $AgenteVersao; tenta de novo em $Horas h (ou quando o servidor publicar outra versao)."
}

# Baixa a versao publicada e confere TUDO antes de encostar no agente atual. Devolve '' (ok) ou o motivo.
function Baixar-E-Validar($Info, [string]$Nova) {
    try {
        Preparar-Https
        if (Test-Path $ArqNovo) { Remove-Item $ArqNovo -Force }
        $wc = New-Object Net.WebClient
        $wc.Headers['X-Chave-Agente'] = $Chave
        $wc.Headers['X-Agente-Servidor'] = $Servidor
        $bytes = $wc.DownloadData("$Servidor/api/agente/atualizacao")
    } catch {
        $m = $_.Exception.Message
        if ($_.Exception.InnerException) { $m += ' / ' + $_.Exception.InnerException.Message }
        return "servidor indisponivel ou download interrompido ($m)"
    }
    if ($Info.tamanho -and $bytes.Length -ne [int]$Info.tamanho) { return "tamanho baixado $($bytes.Length) diferente do anunciado $($Info.tamanho)" }
    $sha = [Security.Cryptography.SHA256]::Create()
    $h = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '')
    if ($h -ne [string]$Info.sha256) { return 'SHA-256 do arquivo baixado nao confere (download incompleto ou alterado)' }
    $txt = [Text.Encoding]::UTF8.GetString($bytes).TrimStart([char]0xFEFF)
    $erros = $null
    [void][Management.Automation.Language.Parser]::ParseInput($txt, [ref]$null, [ref]$erros)
    if ($erros -and $erros.Count) { return "o script novo tem erro de sintaxe (linha $($erros[0].Extent.StartLineNumber): $($erros[0].Message))" }
    if ($txt -notmatch ("(?m)^\`$AgenteVersao = '" + [regex]::Escape($Nova) + "'")) { return "a versao dentro do arquivo nao e a $Nova anunciada" }
    foreach ($par in @(@('Servidor', $Servidor), @('Chave', $Chave), @('Pino', $Pino))) {
        if ($txt -cnotmatch ("(?m)^\`$" + $par[0] + " = '" + [regex]::Escape($par[1]) + "'")) {
            return "o script novo nao fala com o mesmo servidor/chave/certificado (`$$($par[0]) diferente)"
        }
    }
    [IO.File]::WriteAllBytes($ArqNovo, $bytes)
    if ((Hash-Arquivo $ArqNovo) -ne $h) { return 'o arquivo gravado no disco nao confere com o baixado' }
    return ''
}

function Atualizar-Agente($Info) {
    $nova = Txt $Info.versao
    if (-not $nova -or $nova -eq $AgenteVersao) { return }   # mesma versao: nada a fazer
    $est = Ler-Estado
    if ($est.recusada_versao -eq $nova -and $est.recusada_ate) {
        try { if ((Get-Date) -lt [datetime]$est.recusada_ate) { return } } catch {}
    }
    $trava = $null
    try { $trava = [IO.File]::Open($ArqTrava, 'OpenOrCreate', 'ReadWrite', 'None') } catch { return }  # outra execucao ja esta atualizando
    try {
        Escrever-Log "Atualizacao: instalada $AgenteVersao, publicada no servidor $nova. Baixando e conferindo..."
        $motivo = Baixar-E-Validar $Info $nova
        if ($motivo) { if (Test-Path $ArqNovo) { Remove-Item $ArqNovo -Force }; Marcar-Recusa $nova 1 $motivo; return }
        # troca de uma vez: o atual vira .anterior e o novo assume (nunca fica arquivo pela metade)
        try { [IO.File]::Replace($ArqNovo, $ArqAgente, $ArqAnterior, $true) }
        catch {
            Copy-Item $ArqAgente $ArqAnterior -Force
            if ((Hash-Arquivo $ArqAnterior) -ne (Hash-Arquivo $ArqAgente)) { Marcar-Recusa $nova 1 'nao consegui guardar a copia da versao atual'; return }
            Move-Item $ArqNovo $ArqAgente -Force
        }
        if ((Hash-Arquivo $ArqAgente) -ne [string]$Info.sha256) {
            Copy-Item $ArqAnterior $ArqAgente -Force
            Marcar-Recusa $nova 1 'o arquivo trocado nao confere; voltou a versao anterior'; return
        }
        Escrever-Log "Atualizacao: $AgenteVersao -> $nova copiada e conferida (SHA-256 ok). Testando a versao nova..."
        $p = Start-Process -FilePath "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -WindowStyle Hidden -PassThru `
            -ArgumentList @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
                            '-File', "`"$ArqAgente`"", '-PosAtualizacao', '-De', $AgenteVersao)
        $null = $p.Handle   # sem isso o PowerShell 5.1 nao devolve o codigo de saida
        $terminou = $p.WaitForExit(240000)
        if (-not $terminou) { try { $p.Kill() } catch {} }
        if (-not $terminou -or $p.ExitCode -ne 0) {
            Copy-Item $ArqAnterior $ArqAgente -Force
            $porque = if ($terminou) { "terminou com erro (codigo $($p.ExitCode))" } else { 'travou (mais de 4 min)' }
            Marcar-Recusa $nova 24 "a versao nova $porque; voltou para a $AgenteVersao"
        }
    } finally {
        if ($trava) { $trava.Close() }
        Remove-Item $ArqTrava -Force -ErrorAction SilentlyContinue
    }
}

# Roda na versao nova logo depois da troca. Se sair com erro, a versao anterior volta.
function Pos-Atualizacao([string]$Anterior) {
    try { Registrar-Tarefa }   # mudancas na tarefa agendada tambem chegam pela atualizacao
    catch { Escrever-Log "Atualizacao: tarefa agendada mantida como estava ($($_.Exception.Message))." }
    $est = Ler-Estado
    $est.atualizacao = "$Anterior -> $AgenteVersao ok em $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
    $est.recusada_versao = ''; $est.recusada_ate = ''
    Gravar-Estado $est
    try { $null = Executar-Coleta $true }
    catch {
        if (-not $script:ErroRegistrado) { throw }   # erro do script novo (nao da rede): volta a versao anterior
        Escrever-Log 'Atualizacao: versao nova instalada; o envio falhou agora e sera repetido na proxima execucao.'
    }
    Escrever-Log "Atualizacao concluida: $Anterior -> $AgenteVersao."
}

$TarefaDescricao = 'Supertex - agente corporativo de inventario. Envia dados de rede, sistema, hardware, espaco em disco, memoria e programas instalados ao Monitor de Filiais da TI. Nao coleta senhas nem arquivos. Pasta: C:\ProgramData\Supertex\AgenteInventario'

function Registrar-Tarefa {
    # v1.9: Windows 8.1 (6.3) e anteriores: o New-ScheduledTaskTrigger exige -RepetitionDuration junto com o intervalo
    # e o Windows 10+ recusa a duracao "sem fim" por este caminho; o XML (esquema 1.2) vale nos dois
    if (-not (Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue) -or
        [Environment]::OSVersion.Version.Major -lt 10) { Registrar-Tarefa-Xml; return }
    $acao = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
        -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Pasta\agente.ps1`""
    $noBoot = New-ScheduledTaskTrigger -AtStartup
    $repete = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $quem = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $conf = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew `
        -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden
    Register-ScheduledTask -TaskName $TarefaNome -TaskPath $TarefaPasta -Action $acao -Trigger $noBoot, $repete `
        -Principal $quem -Settings $conf -Force -ErrorAction Stop `
        -Description $TarefaDescricao | Out-Null
}

# v1.7 (Windows 7, sem o modulo ScheduledTasks): a mesma tarefa pelo schtasks com XML (esquema 1.2):
# SYSTEM, mais alto privilegio, ao ligar e a cada 5 min sem fim, limite de 10 min, nao duplica,
# roda se perdeu o horario, na bateria tambem, oculta.
function Xml-Tarefa([string]$Usuario = 'S-1-5-18', [string]$Script = "$Pasta\agente.ps1") {
    $x = { param($s) [Security.SecurityElement]::Escape([string]$s) }
    $exe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    $arg = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`""
    $inicio = (Get-Date).AddMinutes(5).ToString('yyyy-MM-ddTHH:mm:ss')
    return @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>$(& $x $TarefaDescricao)</Description></RegistrationInfo>
  <Triggers>
    <BootTrigger><Enabled>true</Enabled></BootTrigger>
    <TimeTrigger>
      <Repetition><Interval>PT5M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
      <StartBoundary>$inicio</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><UserId>$(& $x $Usuario)</UserId><RunLevel>HighestAvailable</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>$(& $x $exe)</Command><Arguments>$(& $x $arg)</Arguments></Exec>
  </Actions>
</Task>
"@
}

function Registrar-Tarefa-Xml([string]$Nome = "$TarefaPasta$TarefaNome", [string]$Usuario = 'S-1-5-18') {
    $arq = Join-Path $Pasta 'tarefa.xml'
    $ErrorActionPreference = 'Continue'   # aviso do schtasks no stderr nao vira excecao: vale o codigo de saida
    try {
        [IO.File]::WriteAllText($arq, (Xml-Tarefa $Usuario), [Text.Encoding]::Unicode)
        $saida = & schtasks.exe /Create /TN $Nome /XML $arq /F 2>&1
        if ($LASTEXITCODE -ne 0) { throw "schtasks falhou ($LASTEXITCODE): $((@($saida) | ForEach-Object { if ($_ -is [Management.Automation.ErrorRecord]) { $_.Exception.Message } else { [string]$_ } } | ForEach-Object { $_.Trim() } | Where-Object { $_ -and $_ -ne 'System.Management.Automation.RemoteException' }) -join ' ')" }
    } finally { Remove-Item $arq -Force -ErrorAction SilentlyContinue }
}

# v1.10: arquivos da pasta voltam a herdar a permissao da pasta (conserta os que a instalacao 1.5 a 1.9 deixou sem
# nenhuma). Se nao der (dono e o SYSTEM), apaga o arquivo: a pasta permite e a instalacao grava de novo o que precisa.
function Reparar-Permissoes {
    $ErrorActionPreference = 'Continue'   # aviso do icacls no stderr nao vira excecao: vale o codigo de saida
    $consertados = 0; $apagados = @()
    foreach ($f in @(Get-ChildItem -LiteralPath $Pasta -Force -ErrorAction SilentlyContinue)) {
        $ok = $false
        try { [IO.File]::OpenRead($f.FullName).Dispose(); $ok = $true } catch {}
        if ($ok -or $f.PSIsContainer) { continue }
        & icacls.exe $f.FullName /reset /Q *> $null
        try { [IO.File]::OpenRead($f.FullName).Dispose(); $consertados++; continue } catch {}
        try { [IO.File]::Delete($f.FullName) } catch {}   # o Remove-Item -Force falha aqui (mexe nos atributos antes)
        if (-not (Test-Path -LiteralPath $f.FullName)) { $apagados += $f.Name }
        else { throw "o arquivo $($f.FullName) esta sem permissao e nao foi possivel consertar nem apagar" }
    }
    if ($consertados -or $apagados.Count) {
        $m = "Permissoes: $consertados arquivo(s) consertado(s)" + $(if ($apagados.Count) { "; apagado(s) e gravado(s) de novo: $($apagados -join ', ')" } else { '' })
        Write-Host $m -ForegroundColor Yellow
        $script:MsgReparo = $m
    }
}

function Instalar-Agente {
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $admin) { Write-Host 'Precisa executar como administrador.' -ForegroundColor Red; exit 1 }
    $jaTinha = Test-Path (Join-Path $Pasta 'agente.ps1')
    New-Item -ItemType Directory -Path $Pasta -Force | Out-Null
    # so SYSTEM e Administradores podem mexer na pasta: o script roda como SYSTEM
    # v1.10: so a pasta (sem /T); os arquivos herdam dela. Com o /T, o icacls tirava a heranca dos arquivos que ja
    # existiam e nao gravava as permissoes novas neles: ficavam sem nenhuma (reinstalar quebrava o agente)
    & icacls.exe $Pasta /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' /Q | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls falhou ($LASTEXITCODE) ao proteger $Pasta" }
    Reparar-Permissoes
    Copy-Item -Path $PSCommandPath -Destination (Join-Path $Pasta 'agente.ps1') -Force
    Set-Content -Path $ArqInstalacao -Value ([guid]::NewGuid().ToString()) -Encoding ASCII
    if (Test-Path $ArqEstado) { Remove-Item $ArqEstado -Force }
    @(
        'Supertex - Agente corporativo de inventario'
        ''
        'Esta pasta e o agente de inventario da TI da Supertex. A cada 5 minutos (tarefa agendada'
        '"\Supertex\Agente de Inventario", conta SYSTEM) ele le dados de rede, sistema e hardware'
        'deste computador, o espaco livre de cada unidade, o uso de memoria, os processos que mais'
        'usam memoria e a lista de programas instalados, e envia ao Monitor de Filiais por HTTPS.'
        'Nao coleta senhas, arquivos, documentos, titulos de janela nem historico de navegacao.'
        ''
        "Servidor: $Servidor"
        'Log de erros: agente.log'
        'Desinstalar: desinstalar_agente.bat como administrador, ou pelo painel do monitor.'
    ) | Set-Content -Path (Join-Path $Pasta 'LEIA-ME.txt') -Encoding ASCII

    Registrar-Tarefa
    if ($script:MsgReparo) { Escrever-Log $script:MsgReparo }
    Escrever-Log ("Agente $AgenteVersao " + $(if ($jaTinha) { 'atualizado' } else { 'instalado' }) + " (servidor $Servidor).")
    if ($jaTinha) { Write-Host 'Agente ja estava instalado: atualizado (sem duplicar).' -ForegroundColor Yellow }
    Write-Host "Tarefa agendada '$TarefaPasta$TarefaNome' criada (SYSTEM, ao ligar o Windows e a cada 5 min)."
    Write-Host 'Primeira coleta e envio...'
    try {
        $r = Executar-Coleta $true
        if ($r.filial) { Write-Host "OK: enviado. Filial identificada pelo gateway: $($r.filial)" -ForegroundColor Green }
        else { Write-Host 'OK: enviado. O gateway deste PC ainda nao tem filial: vincule em Cadastro > Gateways sem filial.' -ForegroundColor Yellow }
    } catch {
        Write-Host "Instalado, mas o envio falhou agora: $($_.Exception.Message)" -ForegroundColor Yellow
        Write-Host 'O agente tenta de novo a cada 5 minutos. Detalhes em agente.log.' -ForegroundColor Yellow
    }
}

# ------------------------------------------------------------------------------- inicio
try {
    if ($Instalar) { Instalar-Agente; exit 0 }
    if ($Desinstalar) { Remover-Agente 'desinstalar_agente'; exit 0 }
    if ($PosAtualizacao) { Pos-Atualizacao $De; exit 0 }
    try { Verificar-Reinicio } catch { Escrever-Log "Reinicio agendado: $($_.Exception.Message)" }   # v1.8
    $r = Executar-Coleta ([bool]$Agora)
    # v1.5: pedidos do painel (reiniciar servico) e lista de servicos nova: executa e manda o resultado na hora
    if ($r -and $r.acao -ne 'desinstalar') {
        $cmds = @(@($r.comandos) | Where-Object { $_ })
        if ($cmds.Count) {
            Executar-Comandos $r
            try { Verificar-Reinicio } catch { Escrever-Log "Reinicio agendado: $($_.Exception.Message)" }   # hora ja chegou: dispara agora
        }
        if ($cmds.Count -or $script:ListaMudou) {
            $script:SemComandos = $true   # pedido entregue nesta ida nao seria executado
            try { $r2 = Executar-Coleta $true; if ($r2) { $r = $r2 } } catch {}
        }
    }
    # o servidor avisa na resposta quando publicou outra versao; servidor fora do ar = segue na atual
    if ($r -and $r.atualizacao -and $r.acao -ne 'desinstalar') { Atualizar-Agente $r.atualizacao }
    exit 0
} catch {
    if (-not $script:ErroRegistrado) { Escrever-Log "Erro: $($_.Exception.Message)" }
    # v1.9: na instalacao o erro aparece na janela do .bat (antes ia so para o agente.log)
    if ($Instalar -or $Desinstalar) { Write-Host "ERRO: $($_.Exception.Message)" -ForegroundColor Red }
    exit 1
}

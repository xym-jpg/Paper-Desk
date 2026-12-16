#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateSet('Check','Deploy','Uninstall','Finish')][string]$Action,
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [string]$DiagnosticPath
)
$ErrorActionPreference = 'Stop'

function Read-WizardConfig([string]$Path, [string]$Operation) {
    $c = Get-Content -Raw -LiteralPath $Path -Encoding UTF8 | ConvertFrom-Json
    # Earlier profiles remain usable for their site and administrator connection.
    foreach ($key in @('entryUser','clientUser','accessMode','webHost','tlsCertPath','tlsKeyPath','memberPort','memberWebUrl','trustedCidrs')) { $c.PSObject.Properties.Remove($key) }
    $keys = @('serverHost','sshAdmin','sshPort','tunnelPort','teamPort','categoryAdmin','backupDir','outputDir','sqliteSnapshot')
    foreach ($field in $c.PSObject.Properties.Name) {
        if ($field -notin $keys) { throw "配置中有未知字段：$field" }
    }
    $fieldsToValidate = $keys
    if ($Operation -eq 'Uninstall') { $fieldsToValidate = @('serverHost','sshAdmin','sshPort') }
    foreach ($field in $fieldsToValidate) {
        if ($null -ne $c.$field -and $c.$field -isnot [string] -and $field -notin @('sshPort','tunnelPort','teamPort')) {
            throw "配置字段需要文本：$field"
        }
        if ([string]$c.$field -match '[\x00-\x1F\x7F]') { throw "配置字段含控制字符：$field" }
    }
    $name = [string]$c.serverHost
    $ip = $null
    $dnsPattern = '^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$'
    if ($name -notmatch $dnsPattern -and -not ($name -match '^[A-Fa-f0-9:.]+$' -and [Net.IPAddress]::TryParse($name,[ref]$ip))) {
        throw '服务器地址需要填写 DNS 名称、IPv4 或 IPv6。端口另填。'
    }
    $loginPattern = '^[A-Za-z_][A-Za-z0-9_.-]{0,63}$'
    if ($c.sshAdmin -notmatch $loginPattern) { throw '请填写有效的服务器 SSH 管理员账号。' }
    $portFields = @('sshPort')
    if ($Operation -in @('Check','Deploy')) {
        $portFields += 'tunnelPort'
    }
    foreach ($field in $portFields) {
        $v = 0
        $min = 1
        if ($field -eq 'tunnelPort') { $min = 1024 }
        if ([string]$c.$field -notmatch '^[0-9]{1,5}$' -or -not [int]::TryParse([string]$c.$field,[ref]$v) -or $v -lt $min -or $v -gt 65535) {
            throw "端口需要在 $min–65535 之间：$field"
        }
    }
    if ($Operation -eq 'Uninstall') {
        return [pscustomobject]@{serverHost=$name; sshAdmin=$c.sshAdmin; sshPort=$c.sshPort}
    }
    if ($Operation -eq 'Finish') { return $c }
    if ($Operation -in @('Check','Deploy') -and ![string]::IsNullOrWhiteSpace([string]$c.teamPort)) {
        $team = 0
        if ($c.teamPort -isnot [string] -and $c.teamPort -isnot [int] -and $c.teamPort -isnot [long]) { throw '团队访问端口需要一个数值。' }
        if ([string]$c.teamPort -notmatch '^[0-9]{1,5}$' -or ![int]::TryParse([string]$c.teamPort,[ref]$team) -or
            ($team -ne 443 -and ($team -lt 1024 -or $team -gt 65535))) {
            throw '团队访问端口可留空，或填 443 或 1024–65535。'
        }
        if ($team -eq $c.sshPort -or $team -eq $c.tunnelPort) { throw '团队访问端口与管理员 SSH 或服务器本机维护端口冲突。' }
        $c.teamPort = $team
    }
    $catName = ([string]$c.categoryAdmin).Trim()
    $count = 0
    for ($i = 0; $i -lt $catName.Length; $i++) {
        $category = [Globalization.CharUnicodeInfo]::GetUnicodeCategory($catName,$i)
        if ($category -in @('Control','Format','Surrogate','PrivateUse','OtherNotAssigned')) {
            throw '分类管理员名称含控制字符或未分配字符。'
        }
        if ([char]::IsSurrogatePair($catName,$i)) { $i++ }
        $count++
    }
    if ($count -lt 1 -or $count -gt 80) { throw '分类管理员名称应为 1–80 个字符。' }
    $c.categoryAdmin = $catName
    foreach ($field in @('backupDir','sqliteSnapshot')) {
        if ($c.$field -and $c.$field -notmatch '^/[^\r\n]+$') { throw "请输入 Linux 服务器上的绝对路径：$field" }
    }
    return $c
}

function Get-UploadList([ValidateSet('Check','Deploy','Uninstall')][string]$Operation = 'Deploy') {
    if ($Operation -eq 'Uninstall') {
        return @('wizard/native/retire.py','wizard/server/retire.py')
    }
    @(
        'wizard/native/install.sh','wizard/native/install.py','wizard/native/backup.py','wizard/native/device_access.py',
        'wizard/native/app/native_site.py','wizard/native/app/paper_app.py','wizard/native/app/paper_identity.py','wizard/native/app/category_auth.py',
        'wizard/native/app/attachments.py','wizard/native/app/excel_backup.py','wizard/native/app/static/index.html',
        'wizard/native/app/excel_import.py','wizard/native/app/paper-import.xlsx',
        'wizard/native/app/static/login.html','wizard/native/app/static/login.css','wizard/native/app/static/login.js',
        'wizard/native/app/static/app.js','wizard/native/app/static/style.css','wizard/native/app/static/attachments.js',
        'wizard/native/app/static/attachments.css','wizard/native/probe.py','wizard/native/team_endpoint.py',
        'wizard/native/app/employee_auth.py','wizard/native/app/backup_feed.py','wizard/native/app/paper_seed.py'
    )
}

function New-UploadArchive([string]$Root, [string]$Archive, [string]$Operation = 'Deploy') {
    Add-Type -AssemblyName System.IO.Compression
    $files = @(Get-UploadList $Operation)
    $seed = 'wizard/native/seed/previous-papers.sqlite3'
    if ($Operation -ne 'Uninstall' -and (Test-Path -LiteralPath (Join-Path $Root $seed))) {
        $files += $seed
    }
    foreach ($relative in $files) {
        $current = $Root
        foreach ($component in $relative.Split('/')) {
            $current = Join-Path $current $component
            $item = Get-Item -Force -LiteralPath $current -ErrorAction Stop
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "发布文件含重定向链接：$relative" }
        }
        if ($item.PSIsContainer) { throw "发布文件缺失：$relative" }
    }
    $fs = [IO.File]::Open($Archive, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {
        $zip = [IO.Compression.ZipArchive]::new($fs,[IO.Compression.ZipArchiveMode]::Create,$true)
        try {
            foreach ($relative in $files) {
                $member = $zip.CreateEntry($relative, [IO.Compression.CompressionLevel]::Optimal)
                $source = [IO.File]::ReadAllBytes((Join-Path $Root $relative))
                # A Windows Git checkout may have CRLF shell scripts; Linux requires LF.
                if ($relative.EndsWith('.sh')) {
                    $enc = [Text.UTF8Encoding]::new($false,$true)
                    $source = $enc.GetBytes($enc.GetString($source).TrimStart([char]0xFEFF).Replace("`r`n","`n"))
                }
                $entryStream = $member.Open()
                try { $entryStream.Write($source,0,$source.Length) } finally { $entryStream.Dispose() }
            }
        } finally { $zip.Dispose() }
    } finally { $fs.Dispose() }
}

function Get-SystemOpenSsh([string]$Name) {
    foreach ($sys in @('Sysnative','System32')) {
        $exe = Join-Path $env:WINDIR "$sys\OpenSSH\$Name.exe"
        if ([IO.File]::Exists($exe)) { return $exe }
    }
    throw "找不到系统 OpenSSH 客户端 $Name.exe。请在 Windows 的可选功能中安装 OpenSSH 客户端，再重试。"
}

# Quote one argv entry for the Microsoft C runtime. PS 5.1 native argument binding
# can remove nested quotes in the shell command even when an argument array is used.
function ConvertTo-WindowsArg([string]$Value) {
    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') { return $Value }
    $inner = [regex]::Replace($Value,'(\\*)"','$1$1\"')
    $inner = [regex]::Replace($inner,'(\\+)$','$1$1')
    return '"' + $inner + '"'
}

function Invoke-ConsoleProgram([string]$Program,[string[]]$Arguments,[string]$WorkingDirectory,[string]$SuccessLine,[ref]$RetireSite) {
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $Program
    $start.WorkingDirectory = $WorkingDirectory
    $start.Arguments = (($Arguments | ForEach-Object { ConvertTo-WindowsArg $_ }) -join ' ')
    $start.UseShellExecute = $false
    # Uninstall is noninteractive on Linux. OpenSSH retains its local console and
    # stderr for host-key/password prompts. Only its remote stdout needs checking.
    if ($SuccessLine) {
        $start.RedirectStandardOutput = $true
        $start.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    }
    $process = [Diagnostics.Process]::Start($start)
    try {
        $lastLine = ''
        $owner = ''
        $endpointOwner = ''
        $endpointPort = 0
        $ambiguous = $false
        if ($SuccessLine) {
            while ($null -ne ($line = $process.StandardOutput.ReadLine())) {
                if ($null -ne $RetireSite -and $line.StartsWith('PAPERDESK_RETIRE_SITE=')) {
                    if ($owner -or $line -cnotmatch '^PAPERDESK_RETIRE_SITE=([0-9a-f]{32})$') { $ambiguous = $true }
                    else { $owner = $Matches[1] }
                } elseif ($null -ne $RetireSite -and $line.StartsWith('PAPERDESK_RETIRE_ENDPOINT_V1=')) {
                    if ($endpointOwner -or $line -cnotmatch '^PAPERDESK_RETIRE_ENDPOINT_V1=([0-9a-f]{32}):([0-9]{1,5})$') {
                        $ambiguous = $true
                    } else {
                        $endpointOwner = $Matches[1]
                        $endpointPort = [int]$Matches[2]
                        if ($endpointPort -gt 65535 -or ($endpointPort -lt 1024 -and $endpointPort -ne 443)) { $ambiguous = $true }
                    }
                }
                Write-Host $line
                if ($line.Length) { $lastLine = $line }
            }
        }
        $process.WaitForExit()
        if ($process.ExitCode -eq 0 -and $SuccessLine -and $lastLine -cne $SuccessLine) {
            Write-Warning '服务器未返回卸载完成标记。请查看终端信息并核对服务器状态。'
            return 254
        }
        if ($null -ne $RetireSite -and $process.ExitCode -eq 0 -and !$ambiguous -and $owner -and (!$endpointOwner -or $endpointOwner -ceq $owner)) {
            $RetireSite.Value = [pscustomobject]@{Owner=$owner;Port=$endpointPort}
        }
        return $process.ExitCode
    } finally { $process.Dispose() }
}

function ConvertTo-ShArg([string]$Value) {
    # Single quotes are closed, emitted as an escaped quote, and reopened.
    return "'" + $Value.Replace("'", "'\''") + "'"
}

function Get-StagePath([string]$Token) {
    if ($Token -cnotmatch '^[a-f0-9]{32}$') { throw '内部临时目录标识无效。' }
    return "/tmp/paperdesk-upload-$Token"
}

function Get-RemoteShellCommand([string]$Script) {
    return 'sh -c ' + (ConvertTo-ShArg $Script)
}

function Get-InstallerCommand($Config,[string]$Operation,[string]$Token,[string]$Hash) {
    if ($Hash -cnotmatch '^[a-f0-9]{64}$') { throw '无效的部署包校验值。' }
    if ($Operation -notin @('Check','Deploy','Uninstall')) { throw '无效操作。' }
    $stage = Get-StagePath $Token
    if ($Operation -eq 'Uninstall') {
        $remoteAction = 'set -- python3 -I -B wizard/native/retire.py remove'
    } else {
        $values = @($Operation.ToLowerInvariant(),[string]$Config.tunnelPort)
        # Preserve the installer CLI's historical optional positions.
        foreach ($value in @('-','-','-','-',$Config.categoryAdmin,$Config.backupDir,$Config.sqliteSnapshot,'-',$Config.teamPort)) {
            if ([string]::IsNullOrWhiteSpace([string]$value)) { $value = '-' }
            $values += $value
        }
        $values += 'ssh-only'
        $argv = ($values | ForEach-Object { ConvertTo-ShArg $_ }) -join ' '
        $remoteAction = 'set -- bash wizard/native/install.sh ' + $argv
    }
    $script = @(
        'set -eu',
        ('trap ' + (ConvertTo-ShArg "rm -rf -- $stage") + ' 0'),
        "trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM",
        "cd -- $stage",
        'command -v python3 >/dev/null || { echo "Python 3 is required on the Linux server" >&2; exit 1; }',
        'command -v sha256sum >/dev/null || { echo "sha256sum is required on the Linux server" >&2; exit 1; }',
        ("printf '%s  paperdesk.zip\n' '$Hash' | sha256sum -c -"),
        'umask 077',
        'mkdir release',
        'python3 -m zipfile -e paperdesk.zip release',
        'cd release',
        $remoteAction,
        'if [ "$(id -u)" = 0 ]; then "$@"; else sudo -n -- env "SSH_CONNECTION=${SSH_CONNECTION-}" "$@"; fi'
    ) -join "`n"
    return Get-RemoteShellCommand $script
}

function New-MemberStagingDirectory {
    # The site key is written only after the directory's owner-only DACL is in place.
    $folder = Join-Path ([IO.Path]::GetTempPath()) ('paperdesk-member-' + [Guid]::NewGuid().ToString('N'))
    if ([IO.Directory]::Exists($folder) -or [IO.File]::Exists($folder)) { throw '普通包临时目录冲突。' }
    $owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetOwner($owner)
    $acl.SetAccessRuleProtection($true,$false)
    $inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($owner,'FullControl',$inherit,'None','Allow'))
    $created = [IO.Directory]::CreateDirectory($folder,$acl)
    if ($created.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '普通包临时目录含重定向链接。' }
    $actual = $created.GetAccessControl()
    $rules = @($actual.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]))
    if (!$actual.AreAccessRulesProtected -or $actual.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $owner.Value -or
        $rules.Count -ne 1 -or $rules[0].IdentityReference.Value -ne $owner.Value) {
        throw '无法建立限当前管理员读取的临时目录。'
    }
    return $created.FullName
}

function Remove-MemberStagingDirectory([string]$Folder) {
    # Only the two files created by this delivery may be removed. Never recurse.
    $path = [IO.Path]::GetFullPath($Folder)
    $tempRoot = ([IO.Path]::GetFullPath([IO.Path]::GetTempPath())).TrimEnd([IO.Path]::DirectorySeparatorChar)
    if ([IO.Path]::GetDirectoryName($path) -ne $tempRoot -or [IO.Path]::GetFileName($path) -cnotmatch '^paperdesk-member-[0-9a-f]{32}$') {
        throw '成员临时目录不属于本次交付使用的临时路径。'
    }
    $timer = [Diagnostics.Stopwatch]::StartNew()
    do {
        try {
            $attributes = [IO.File]::GetAttributes($path)
            if (($attributes -band [IO.FileAttributes]::ReparsePoint) -or !($attributes -band [IO.FileAttributes]::Directory)) {
                throw '成员临时目录已被替换。'
            }
            [IO.File]::Delete((Join-Path $path 'identity'))
            [IO.File]::Delete((Join-Path $path 'known_hosts'))
            [IO.Directory]::Delete($path, $false)
            return
        } catch {
            $failure = $_.Exception.GetBaseException()
            $errorCode = $failure.HResult -band 0xffff
            if ($failure -is [IO.FileNotFoundException] -or $failure -is [IO.DirectoryNotFoundException]) { return }
            if ($failure -isnot [IO.IOException] -or $errorCode -notin @(32,33) -or $timer.ElapsedMilliseconds -ge 3000) { throw }
            Start-Sleep -Milliseconds 100
        }
    } while ($true)
}

function Read-MemberIssue([IO.TextReader]$Reader) {
    $public = $null
    $payload = $null
    $keys = @()
    $done = $false
    $invalid = $false
    while ($null -ne ($line = $Reader.ReadLine())) {
        if (!$line) { continue }
        if ($done) { $invalid = $true; continue }
        if ($line.StartsWith('PAPERDESK_MEMBER_PRIVATE_V1=')) {
            if ($payload -or $line -cnotmatch '^PAPERDESK_MEMBER_PRIVATE_V1=([A-Za-z0-9+/]{200,2000}={0,2})$') { $invalid = $true; continue }
            $payload = $Matches[1]
        } elseif ($line.StartsWith('PAPERDESK_MEMBER_PUBLIC_V1=')) {
            if ($public -or $line -cnotmatch '^PAPERDESK_MEMBER_PUBLIC_V1=(ssh-ed25519 [A-Za-z0-9+/]{68})$') { $invalid = $true; continue }
            $public = $Matches[1]
        } elseif ($line.StartsWith('PAPERDESK_HOST_KEY=')) {
            if ($keys.Count -ge 12 -or $line -cnotmatch '^PAPERDESK_HOST_KEY=((?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]{16,4096}={0,2})$') { $invalid = $true; continue }
            if ($Matches[1] -cin $keys) { $invalid = $true; continue }
            $keys += $Matches[1]
        } elseif ($line -ceq 'PAPERDESK_MEMBER_ISSUE_OK') { $done = $true }
        elseif ($line.StartsWith('PAPERDESK_')) { $invalid = $true }
    }
    if (!$done -or $invalid -or !$payload -or !$public -or !$keys.Count) { throw '服务器未返回完整、有效的普通客户端签发回执。' }
    try { $bytes = [Convert]::FromBase64String($payload) } catch { throw '服务器签发的普通客户端凭据格式无效。' }
    return [pscustomobject]@{PrivateBytes=$bytes;PublicKey=$public;HostKeys=$keys}
}

function Get-MemberIssue([string]$Program,[string[]]$Options,[string]$Remote,[string]$KeyPath) {
    $command = 'set -eu; set -- python3 -I -B /home/Paper_Registration/release/wizard/native/device_access.py issue; if [ "$(id -u)" = 0 ]; then exec "$@"; else exec sudo -n -- "$@"; fi'
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $Program
    $argsList = $Options + @('-T',$Remote,(Get-RemoteShellCommand $command))
    $start.Arguments = (($argsList | ForEach-Object { ConvertTo-WindowsArg $_ }) -join ' ')
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $issued = $null
    $process = [Diagnostics.Process]::Start($start)
    try {
        try { $issued = Read-MemberIssue $process.StandardOutput }
        finally { $process.WaitForExit() }
        if ($process.ExitCode -ne 0) { throw '服务器签发失败。旧站点请先在本版向导完成一次部署。' }
        $stream = [IO.File]::Open($KeyPath,'CreateNew','Write','None')
        try { $stream.Write($issued.PrivateBytes,0,$issued.PrivateBytes.Length) } finally { $stream.Dispose() }
        return [pscustomobject]@{PublicKey=$issued.PublicKey;HostKeys=$issued.HostKeys}
    } finally {
        if ($issued -and $issued.PrivateBytes) { [Array]::Clear($issued.PrivateBytes,0,$issued.PrivateBytes.Length) }
        $process.Dispose()
    }
}

function Test-IssuedMember($Root,$Config,$Receipt,$Issued,[string]$KeyPath) {
    . (Join-Path $Root 'wizard/client/DeviceTunnel.ps1')
    . (Join-Path $Root 'wizard/client/Web-Common.ps1')
    $server = Get-PdHost $Config.serverHost
    $hostLabel = if ($Config.sshPort -eq 22) { $server } else { '[' + $server + ']:' + $Config.sshPort }
    $hostsPath = Join-Path ([IO.Path]::GetDirectoryName($KeyPath)) 'known_hosts'
    $entries = foreach ($hostKey in $Issued.HostKeys) { $hostLabel + ' ' + $hostKey }
    [IO.File]::WriteAllLines($hostsPath,[string[]]@($entries),[Text.Encoding]::ASCII)
    $memberTunnel = Open-PdDeviceTunnel -Server $server -SshPort $Config.sshPort -KeyPath $KeyPath -KnownHostsPath $hostsPath
    try { return Test-TeamEndpoint $Root '127.0.0.1' $memberTunnel.Port $Receipt.Pin }
    finally { $memberTunnel.Dispose() }
}

function Get-DeploymentReceipt([string]$Program,[string[]]$Options,[string]$Remote) {
    # SSH captures only remote stdout; its console still handles password or host-key prompts.
    $read = 'set -eu; read_info() { set -- python3 -I -B /home/Paper_Registration/release/wizard/native/install.py "$1"; if [ "$(id -u)" = 0 ]; then "$@"; else sudo -n -- "$@"; fi; }; read_info client-info; read_info backup-info || echo PAPERDESK_BACKUP_UNAVAILABLE'
    $argv = $Options + @('-T',$Remote,(Get-RemoteShellCommand $read))
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $Program
    $start.Arguments = (($argv | ForEach-Object { ConvertTo-WindowsArg $_ }) -join ' ')
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $process = [Diagnostics.Process]::Start($start)
    try {
        $pin = $null
        $token = $null
        $invalid = $false
        $badBackup = $false
        while ($null -ne ($line = $process.StandardOutput.ReadLine())) {
            if ($line.StartsWith('PAPERDESK_TEAM_V1=')) {
                if ($pin -or $line -cnotmatch '^PAPERDESK_TEAM_V1=([0-9]{1,5}):([0-9a-f]{64})$') { $invalid = $true; continue }
                $port = [int]$Matches[1]
                $pin = $Matches[2]
            } elseif ($line.StartsWith('PAPERDESK_BACKUP_V1=')) {
                if ($token -or $line -cnotmatch '^PAPERDESK_BACKUP_V1=([0-9a-f]{32}):([0-9a-f]{64})$') { $badBackup = $true; continue }
                $owner = $Matches[1]
                $token = $Matches[2]
            } elseif ($line -ceq 'PAPERDESK_BACKUP_UNAVAILABLE') { $badBackup = $true }
        }
        $process.WaitForExit()
        if ($process.ExitCode -ne 0 -or $invalid -or !$pin -or ($port -ne 443 -and $port -lt 1024) -or $port -gt 65535) {
            throw '服务器未返回有效的站点端口和证书指纹。请确认已部署此版本，管理员有权读取配置。'
        }
        if ($badBackup -or !$token) { $owner = $null; $token = $null }
        return [pscustomobject]@{Port=$port;Pin=$pin;Owner=$owner;Token=$token}
    } finally { $process.Dispose() }
}

function Test-TeamEndpoint([string]$Root,[string]$Server,[int]$Port,[string]$Pin) {
    . (Join-Path $Root 'wizard/client/Client-Common.ps1')
    $relay = New-PdRelay $Server $Port $Pin
    try {
        $listening = $relay.RunAsync()
        return Test-PdEndpoint ('http://127.0.0.1:' + $relay.Port) -Loopback
    } finally { $relay.Dispose() }
}

function Open-DeliverySshTunnel($Root, $Config, $Receipt) {
    . (Join-Path $Root 'wizard/client/SshTunnel.ps1')
    return Open-PdSshTunnel -Server $Config.serverHost -SshPort $Config.sshPort -UserName $Config.sshAdmin -TeamPort $Receipt.Port
}

function Write-DeliveryReport([string]$Path, $Report) {
    if (!$Path) { return }
    $temporary = $Path + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    try {
        $json = $Report | ConvertTo-Json -Depth 3 -Compress
        [IO.File]::WriteAllText($temporary,$json,[Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temporary,$Path,[System.Management.Automation.Language.NullString]::Value) }
        else { [IO.File]::Move($temporary,$Path) }
    } catch { Write-Warning '向导暂时无法读取交付进度，请查看终端中的结果。' }
    finally { try { if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) } } catch { } }
}

function Complete-LocalDelivery($Config,[string]$Settings,[string]$Root,[string]$Program,[string[]]$Options,[string]$Remote) {
    $result = [pscustomobject][ordered]@{
        format='paperdesk-delivery-v1'; outcome='running'; packagePath=''; teamPort=$null; accessMode='member-ssh'
        gateway='pending'; backupTask='Unconfirmed'; backupSync='pending'; backupUnattended='unconfirmed'
        snapshotCount=$null; cleanup='not-needed'; message=''
    }
    Write-Host '正在通过管理员 SSH 连接读取已部署站点的端口和凭据。'
    try { $receipt = Get-DeploymentReceipt $Program $Options $Remote }
    catch {
        $result.outcome = 'partial'
        $result.gateway = 'unverified'
        $result.backupSync = 'not-attempted'
        $result.message = "未取得站点的交付配置。$($_.Exception.Message) 请核对管理员 SSH 权限，再运行「维护\重新生成客户端.cmd」。"
        Write-Host $result.message
        Write-DeliveryReport $DiagnosticPath $result
        return $result
    }
    $result.teamPort = $receipt.Port
    $ready = $false
    $folder = $null
    $tunnel = $null
    $localPort = 0
    $backup = $null
    $backupError = ''
    $cleanupMessage = ''
    $zipMessage = '尚未生成普通客户端。'
    $gatewayMessage = '本次未验证普通客户端入口。'
    try {
        Write-Host '正在通过管理员 SSH 签发仅供本站论文网页访问的普通客户端。'
        $folder = New-MemberStagingDirectory
        $keyPath = Join-Path $folder 'identity'
        $issued = Get-MemberIssue $Program $Options $Remote $keyPath
        $builder = Join-Path $Root 'wizard/client/Build-Client.ps1'
        $package = & $builder -ConfigPath $Settings -TeamPort $receipt.Port -TlsPin $receipt.Pin -SshHostKeys $issued.HostKeys -MemberKeyPath $keyPath -MemberPublicKey $issued.PublicKey
        if ($package -isnot [string] -or ![IO.File]::Exists($package)) { throw '未取得普通客户端 ZIP 文件。' }
        $result.packagePath = $package
        $zipMessage = "普通用户客户端已生成，分发前请核对下方验证结果：$package"
        Write-Host $zipMessage
        $ready = Test-IssuedMember $Root $Config $receipt $issued $keyPath
        if ($ready) { $gatewayMessage = "已通过普通客户端 SSH 身份验证本站证书和登记页。同事可使用上方 ZIP 访问论文登记台。" }
        else { $gatewayMessage = '普通客户端已生成，尚未通过站点证书与登记页验证。请核对服务状态及 SSH 可达性。' }
    } catch {
        $gatewayMessage = '普通客户端交付未全部完成。' + $_.Exception.Message
    } finally {
        if ($folder) {
            try {
                Remove-MemberStagingDirectory $folder
                $result.cleanup = 'complete'
            } catch {
                $result.cleanup = 'pending'
                $cleanupMessage = "Windows 尚未清理管理员临时目录 $folder 。请在占用解除后检查该目录中的临时凭据文件。$($_.Exception.GetBaseException().Message)"
            }
        }
    }
    $result.gateway = if ($ready) { 'verified' } else { 'unverified' }
    Write-Host $gatewayMessage
    if ($cleanupMessage) { Write-Warning $cleanupMessage }
    $memberMessages = @($zipMessage,$gatewayMessage)
    if ($cleanupMessage) { $memberMessages += $cleanupMessage }
    $result.message = ($memberMessages + '正在核对管理员本机备份。') -join [Environment]::NewLine
    Write-DeliveryReport $DiagnosticPath $result

    try {
        if ($receipt.Token -and $receipt.Owner) {
            Write-Host '正在使用管理员 SSH 连接核对本机备份。'
            try {
                $tunnel = Open-DeliverySshTunnel $Root $Config $receipt
                if ($tunnel -and !$tunnel.HasExited) { $localPort = [int]$tunnel.Port }
            } catch { Write-Warning ('管理员备份 SSH 连接未建立。' + $_.Exception.Message) }
            $enroll = Join-Path $Root 'wizard/backup/Install-Backup.ps1'
            try {
                $backupArgs = @{
                    ServerHost=$Config.serverHost; Port=$receipt.Port; Pin=$receipt.Pin; Owner=$receipt.Owner
                    Token=$receipt.Token; Destination='D:\00Document\07论文\服务器论文数据备份'
                    Transport='ssh'; SshPort=$Config.sshPort; SshUser=$Config.sshAdmin
                    InitialLocalPort=$localPort; EnrollmentResult=[ref]$backup
                }
                & $enroll @backupArgs | Out-Host
            } catch { $backupError = $_.Exception.Message.Replace($receipt.Token,'[已隐藏]') }
        } else {
            $backupError = '服务器未返回可用的备份配置，请核对管理员读取备份信息的权限。'
        }
    } finally {
        if ($tunnel) {
            try { $tunnel.Dispose() } catch { Write-Warning '管理员 SSH 验证连接未能正常关闭，请核对其终端窗口。' }
        }
    }
    if ($backup) { $result.backupTask = $backup.RegistrationState }
    if ($backup -and $backup.TaskRegistered) {
        $taskMessage = 'Windows 自动备份任务已登记。'
        if ($backup.RegistrationState -eq 'Existing') { $taskMessage = '已确认先前登记的 Windows 自动备份任务。' }
    } elseif ($result.backupTask -eq 'Missing') { $taskMessage = 'Windows 自动备份任务未登记。' }
    else { $taskMessage = '本次未能确认 Windows 自动备份任务。' }
    if ($backup -and $backup.SyncSucceeded) {
        $result.snapshotCount = $backup.SnapshotCount
        if ($backup.SnapshotAvailable) {
            $result.backupSync = 'verified'
            $syncMessage = "已核实本地 $($backup.SnapshotCount) 份备份，本次新增 $($backup.Downloaded) 份。目录：$($backup.Destination)"
        } else {
            $result.backupSync = 'no-snapshots'
            $syncMessage = '已读取服务器备份目录，当前没有可同步的快照。'
        }
    } elseif (!$receipt.Token -or ($backup -and $backup.PSObject.Properties['SyncAttempted'] -and !$backup.SyncAttempted)) {
        $result.backupSync = 'not-attempted'
        $syncMessage = '本次未开始同步。'
    } else {
        $result.backupSync = 'unconfirmed'
        $syncMessage = '本次尚未确认备份已同步到本机。'
    }
    $autoMessage = ''
    if ($backup -and $backup.UnattendedVerified) {
        $result.backupUnattended = 'verified'
        $autoMessage = '已验证无人值守备份连接。'
    } elseif ($backup -and $backup.TaskRegistered) {
        $result.backupUnattended = 'unverified'
        $autoMessage = if ($localPort) {
            '定时任务的 SSH 免交互验证未通过。若刚才使用密码登录，请为运行备份的 Windows 账号配置服务器已授权的个人 SSH 密钥。'
        } else { '无人值守备份连接尚未通过。' }
        if ($backup.UnattendedDetail) {
            $detail = ([string]$backup.UnattendedDetail).Replace($receipt.Token,'[已隐藏]')
            if (!$backupError -or !$backupError.Contains($detail)) { $autoMessage += ' ' + $detail }
        }
    }
    $backupMessage = @($taskMessage,$syncMessage,$autoMessage) -join ' '
    if ($backupError) { $backupMessage += ' ' + $backupError }
    Write-Host $backupMessage
    $result.message = ($memberMessages + $backupMessage) -join [Environment]::NewLine
    if ($result.packagePath -and $ready -and $backup -and $backup.TaskRegistered -and $result.backupSync -eq 'verified' -and $result.backupUnattended -eq 'verified' -and !$backupError -and !$cleanupMessage) {
        $result.outcome = 'complete'
    } else {
        $result.outcome = 'partial'
        $hint = '入口或备份条件更新后，可运行「维护\重新生成客户端.cmd」核对结果。'
        $result.message += [Environment]::NewLine + $hint
        Write-Host $hint
    }
    Write-DeliveryReport $DiagnosticPath $result
    return $result
}

function Invoke-WizardOperation([string]$Operation,[string]$SettingsFile) {
    $settingsPath = (Resolve-Path -LiteralPath $SettingsFile).ProviderPath
    $cfg = Read-WizardConfig $settingsPath $Operation
    $release = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
    $builder = Join-Path $release 'wizard\client\Build-Client.ps1'
    if ($Operation -eq 'Deploy' -and -not [IO.File]::Exists($builder)) { throw '发布包缺少访问包生成器。请完整解压管理员包。' }
    $ssh = Get-SystemOpenSsh 'ssh'
    $serverName = [string]$cfg.serverHost
    $target = "$($cfg.sshAdmin)@$serverName"
    $scpServer = $serverName
    if ($serverName.Contains(':')) { $scpServer = "[$serverName]" }
    $options = @('-o','StrictHostKeyChecking=ask','-o','ConnectTimeout=20','-o','ForwardAgent=no','-o','ClearAllForwardings=yes')
    $sshOptions = $options + @('-p',[string]$cfg.sshPort)
    if ($Operation -eq 'Finish') {
        Complete-LocalDelivery $cfg $settingsPath $release $ssh $sshOptions $target
        return
    }
    $scp = Get-SystemOpenSsh 'scp'
    $token = [guid]::NewGuid().ToString('N')
    $stage = Get-StagePath $token
    $temp = Join-Path ([IO.Path]::GetTempPath()) "paperdesk-upload-$token"
    $tempRoot = [IO.Path]::GetDirectoryName($temp)
    $uploadRelative = "paperdesk-upload-$token/paperdesk.zip"
    $zip = Join-Path $temp 'paperdesk.zip'
    if ([IO.Directory]::Exists($temp) -or [IO.File]::Exists($temp)) { throw '本地临时目录冲突，请重新运行。' }
    [void][IO.Directory]::CreateDirectory($temp)
    $stageOwned = $false
    $retiredSite = $null
    try {
        Write-Host '正在打包本次操作需要的文件。首次连接时请核对服务器 SSH 主机指纹。'
        New-UploadArchive $release $zip $Operation
        $digest = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
        $prepare = Get-RemoteShellCommand "set -eu; umask 077; mkdir -m 700 -- $stage"
        $rc = Invoke-ConsoleProgram $ssh ($sshOptions + @('-T',$target,$prepare)) $tempRoot
        if ($rc -ne 0) { throw "SSH 连接或临时目录创建失败（退出码 $rc）。" }
        $stageOwned = $true
        Write-Host '正在上传维护文件。凭据由系统 SSH 客户端在终端中读取。'
        $dest = "$($cfg.sshAdmin)@${scpServer}:$stage/paperdesk.zip"
        $rc = Invoke-ConsoleProgram $scp ($options + @('-P',[string]$cfg.sshPort,$uploadRelative,$dest)) $tempRoot
        if ($rc -ne 0) { throw "上传未完成（退出码 $rc）。" }
        Write-Host "正在服务器上校验 SHA-256 并执行 $Operation。"
        $command = Get-InstallerCommand $cfg $Operation $token $digest
        if ($Operation -eq 'Uninstall') {
            $rc = Invoke-ConsoleProgram $ssh ($sshOptions + @('-T',$target,$command)) $tempRoot 'PAPERDESK_RETIRE_OK' ([ref]$retiredSite)
        } else {
            $rc = Invoke-ConsoleProgram $ssh ($sshOptions + @('-tt',$target,$command)) $tempRoot
        }
        # The remote shell removes its stage on success and installer errors.
        # Transport failures may occur before the shell installs its cleanup trap.
        if ($rc -eq 0) { $stageOwned = $false }
        if ($rc -ne 0) { throw "服务器未完成 $Operation（退出码 $rc）。请查看上方的服务器信息；已有站点的端口、分类管理员和异机备份配置应与原部署一致。" }
    } finally {
        if ($stageOwned) {
            try {
                $cleanup = Get-RemoteShellCommand "rm -rf -- $stage"
                $rc = Invoke-ConsoleProgram $ssh ($sshOptions + @('-T',$target,$cleanup)) $tempRoot
                if ($rc -ne 0) { Write-Warning "服务器暂不可达，请管理员清理本次临时目录 $stage。" }
            } catch { Write-Warning "未核实服务器临时目录清理结果：$stage" }
        }
        try {
            [IO.File]::Delete($zip)
            [IO.Directory]::Delete($temp,$false)
        } catch { Write-Warning "本次上传的临时文件暂未清理。请在占用解除后核对 $temp 。" }
    }
    if ($Operation -eq 'Uninstall') {
        Write-Host '服务器卸载操作已完成。退役状态和保留数据的位置见上方服务器信息。'
        if ($retiredSite) {
            try {
                $cleanupArguments = @{ServerHost=$cfg.serverHost;Owner=$retiredSite.Owner}
                if ($retiredSite.Port) { $cleanupArguments.Port = $retiredSite.Port }
                & (Join-Path $release 'wizard/backup/Remove-Backup.ps1') @cleanupArguments
            } catch { Write-Warning "服务器已卸载。清理当前电脑的备份任务时遇到问题：$($_.Exception.Message)" }
        }
        return
    }
    if ($Operation -eq 'Check') {
        Write-Host '服务器检查已完成。'
        return
    }
    Write-Host '服务器部署成功。正在生成普通用户客户端、验证成员入口，并核对管理员本机备份。'
    Complete-LocalDelivery $cfg $settingsPath $release $ssh $sshOptions $target
}

if ($MyInvocation.InvocationName -ne '.') {
    try {
        $delivery = Invoke-WizardOperation $Action $ConfigPath
        if ($Action -in @('Deploy','Finish') -and $delivery.outcome -eq 'partial') { exit 3 }
        exit 0
    } catch {
        [Console]::Error.WriteLine("操作未完成。$($_.Exception.Message)")
        exit 1
    }
}

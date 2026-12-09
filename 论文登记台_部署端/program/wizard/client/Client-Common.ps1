Set-StrictMode -Version 2
. (Join-Path $PSScriptRoot 'Web-Common.ps1')

function Get-PdPort {
    param([object]$Value, [switch]$Service)
    if ($Value -is [array] -or [string]$Value -notmatch '^\d{1,5}$') { throw '端口必须是 1–65535 的整数。' }
    $number = [int]$Value
    if ($number -lt 1 -or $number -gt 65535) { throw '端口必须是 1–65535 的整数。' }
    if ($Service -and $number -ne 443 -and $number -lt 1024) { throw '团队端口须为 443 或 1024–65535。' }
    return $number
}

function Get-PdOptional {
    param($Object, [string]$Name)
    $property = $Object.PSObject.Properties[$Name]
    if ($null -ne $property) { return $property.Value }
    return $null
}

function Read-PdResponse {
    param([uri]$Uri, [bool]$LocalOnly)
    $request = [Net.HttpWebRequest]::CreateHttp($Uri)
    $request.Method = 'GET'
    $request.AllowAutoRedirect = $false
    $request.UseDefaultCredentials = $false
    $request.Credentials = $null
    $request.PreAuthenticate = $false
    if ($LocalOnly) {
        # The local relay establishes and authenticates its remote connection before HTTP can respond.
        $request.Timeout = 50000
        $request.ReadWriteTimeout = 15000
    } else {
        $request.Timeout = 8000
        $request.ReadWriteTimeout = 6500
    }
    $request.KeepAlive = $false
    if ($LocalOnly) { $request.Proxy = $null }
    $response = $null
    try {
        try { $response = [Net.HttpWebResponse]$request.GetResponse() }
        catch [Net.WebException] {
            if ($null -eq $_.Exception.Response) { throw }
            $response = [Net.HttpWebResponse]$_.Exception.Response
        }
        $code = [int]$response.StatusCode
        $body = ''
        if ($code -eq 200) {
            $isHealth = ($Uri.AbsolutePath -eq '/_lb/ready')
            $reader = New-Object IO.StreamReader($response.GetResponseStream())
            try {
                $limit = if ($isHealth) { 2049 } else { 16384 }
                $buffer = New-Object char[] $limit
                $count = $reader.ReadBlock($buffer,0,$buffer.Length)
                if ($isHealth -and $count -gt 2048) { throw '就绪返回内容过长。' }
                $body = [string]::new($buffer,0,$count)
            } finally { $reader.Dispose() }
        }
        return [pscustomobject]@{Status=$code; Marker=$response.Headers['X-Paperdesk-Wizard'];
            Page=$response.Headers['X-Paperdesk-Page']; ContentType=$response.ContentType; Body=$body}
    } finally { if ($null -ne $response) { $response.Dispose() } }
}

function Test-PdEndpoint {
    param([string]$Origin, [switch]$Loopback)
    try {
        if (-not $Loopback -and $null -ne [Net.ServicePointManager]::ServerCertificateValidationCallback) {
            return $false
        }
        $health = Read-PdResponse -Uri ($Origin + '/_lb/ready') -LocalOnly ([bool]$Loopback)
        if ($health.Status -ne 200 -or $health.Marker -cne 'public-v1') { return $false }
        $payload = ConvertFrom-Json -InputObject $health.Body -ErrorAction Stop
        if ($payload.ok -isnot [bool] -or -not $payload.ok) { return $false }
        $homeResponse = Read-PdResponse -Uri ($Origin + '/') -LocalOnly ([bool]$Loopback)
        return ($homeResponse.Status -eq 200 -and $homeResponse.Page -ceq 'registry-v1' -and
            $homeResponse.ContentType -match '^text/html(?:\s*;|$)' -and
            $homeResponse.Body.Contains('<title>论文登记台</title>'))
    } catch { return $false }
}

function New-PdRelay {
    param([string]$Server, [int]$Port, [string]$Pin, [string]$SiteKey)
    if ($Pin -cnotmatch '^[0-9a-f]{64}$') { throw '服务器证书指纹缺失或无效，请重新获取客户端。' }
    if (-not ('PaperDeskTeamRelay' -as [type])) { Add-Type -Path (Join-Path $PSScriptRoot 'TeamRelay.cs') }
    if (!$SiteKey) { $SiteKey = "$Server/$Port" }
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $hash = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($SiteKey)) } finally { $sha.Dispose() }
    $preferred = 20000 + (([int]$hash[0] * 256 + [int]$hash[1]) % 24000)
    return [PaperDeskTeamRelay]::new($Server,$Port,$Pin,$preferred)
}

function Install-PdShortcuts([string]$Directory) {
    $desktop = [Environment]::GetFolderPath('DesktopDirectory')
    if (!$desktop) { throw '无法定位桌面。请直接在解压目录打开启动脚本。' }
    $source = Join-Path $Directory 'Open-PaperDesk.cmd'
    $destination = Join-Path $desktop '论文登记台.lnk'
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($destination)
    if ([IO.File]::Exists($destination) -and $shortcut.TargetPath -ine $source) {
        Write-Warning "同名快捷方式已指向其他位置，已跳过：$destination"
        return
    }
    $shortcut.TargetPath = $source
    $shortcut.WorkingDirectory = $Directory
    $shortcut.Description = '打开团队论文登记台'
    $shortcut.Save()
    Write-Host "快捷方式已就绪：$destination"
}

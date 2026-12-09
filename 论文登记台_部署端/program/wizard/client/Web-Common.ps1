Set-StrictMode -Version 2

function Get-PdHost {
    param([object]$Value)
    if ($Value -isnot [string] -or [string]::IsNullOrWhiteSpace($Value) -or
        $Value.Length -gt 253 -or $Value -match '[^a-zA-Z0-9.:-]') {
        throw '主机地址须为 IP 或 DNS 名称。'
    }
    $address = $null
    if ([Net.IPAddress]::TryParse($Value, [ref]$address)) {
        if ($address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetwork -and
            $address.ToString() -cne $Value) { throw 'IPv4 地址须使用四段标准十进制格式。' }
        return $address.ToString()
    }
    $name = $Value.TrimEnd('.')
    if (-not $name -or $name -match '^\d[\d.]*$') { throw '无效的主机名。' }
    foreach ($label in $name.Split('.')) {
        if ($label -notmatch '^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$') {
            throw '无效的 DNS 主机名。'
        }
    }
    return $name.ToLowerInvariant()
}

function Get-PdWebOrigin {
    param([string]$Name)
    $valid = Get-PdHost $Name
    if ($valid.Contains(':')) { return "https://[$valid]" }
    return "https://$valid"
}

function Get-PdEmployeeStartUrl {
    param([string]$Url, [string]$WindowsUser)
    if ($WindowsUser -notmatch '\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\z' -or
        $WindowsUser -in @('Administrator','SYSTEM','root','Guest','DefaultAccount','WDAGUtilityAccount')) {
        $WindowsUser = ''
    }
    # Fragments stay in the browser. Preserve deep links and replace only the employee hint.
    $parts = $Url.Split([char[]]'#', 2)
    $fragment = @()
    if ($parts.Length -eq 2) {
        foreach ($field in $parts[1].Split('&')) {
            if ($field -and [Uri]::UnescapeDataString(($field -split '=',2)[0]) -cne 'employee') {
                $fragment += $field
            }
        }
    }
    $fragment += 'employee=' + [Uri]::EscapeDataString($WindowsUser)
    return $parts[0] + '#' + ($fragment -join '&')
}

function Open-PdBrowser {
    param([string]$Url)
    $Url = Get-PdEmployeeStartUrl $Url ([Environment]::UserName)
    Write-Host "浏览器地址：$Url"
    try { Start-Process -FilePath $Url -ErrorAction Stop }
    catch { Write-Warning '无法自动打开默认浏览器，请复制上面的地址。' }
}

function Get-PdHttpsOrigin([string]$Value) {
    if ($Value -notmatch '\Ahttps://(?<site>\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::(?<port>[0-9]{1,5}))?/?\z') {
        throw '请填写登记台的完整 HTTPS 站点根网址，可包含端口。'
    }
    $hostText = $Matches['site']
    $port = if ($Matches['port']) { [int]$Matches['port'] } else { 443 }
    if ($hostText.StartsWith('[')) {
        $ipv6 = $null
        if (![Net.IPAddress]::TryParse($hostText.Trim('[',']'),[ref]$ipv6) -or
            $ipv6.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetworkV6) { throw 'HTTPS 地址中的 IPv6 主机无效。' }
    }
    $site = Get-PdHost ($hostText.Trim('[',']'))
    if ($port -lt 1 -or $port -gt 65535) { throw 'HTTPS 端口须为 1 至 65535。' }
    $origin = Get-PdWebOrigin $site
    if ($port -ne 443) { $origin += ':' + $port }
    return $origin
}

function Get-PdTeamWebOrigin([string]$Value) {
    $uri = $null
    if ([Uri]::TryCreate($Value,[UriKind]::Absolute,[ref]$uri) -and $uri.Scheme -in @('http','https')) {
        $name = $uri.DnsSafeHost.Trim('[',']').TrimEnd('.').ToLowerInvariant()
        $ip = $null
        $localTarget = $name -eq 'localhost' -or $name.EndsWith('.localhost')
        if ([Net.IPAddress]::TryParse($name,[ref]$ip)) {
            if ($ip.IsIPv4MappedToIPv6) { $ip = $ip.MapToIPv4() }
            $localTarget = [Net.IPAddress]::IsLoopback($ip) -or
                $ip.Equals([Net.IPAddress]::Any) -or $ip.Equals([Net.IPAddress]::IPv6Any)
        }
        if ($localTarget) {
            throw '127.0.0.1、localhost 等地址指向每位同事自己的电脑。请填写团队成员都能通过办公浏览器打开的登记台 HTTPS 网址。'
        }
    }
    return Get-PdHttpsOrigin $Value
}

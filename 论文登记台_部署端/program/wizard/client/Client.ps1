[CmdletBinding()]
param([ValidateSet('Employee','Install')][string]$Mode='Employee',[switch]$ValidateOnly)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Client-Common.ps1')
if ($Mode -eq 'Install') { Install-PdShortcuts $PSScriptRoot; return }
. (Join-Path $PSScriptRoot 'MemberIdentity.ps1')
. (Join-Path $PSScriptRoot 'DeviceTunnel.ps1')

$configPath = Join-Path $PSScriptRoot 'client.json'
$key = Join-Path $PSScriptRoot 'member-access.key'
if (![IO.File]::Exists($configPath) -or ![IO.File]::Exists($key)) {
    throw '请完整解压管理员在部署后生成的 client-paperdesk-members-*.zip，再双击 Open-PaperDesk.cmd。'
}
$config = Get-Content -Raw -Encoding UTF8 -LiteralPath $configPath | ConvertFrom-Json
if ((Get-PdOptional $config 'accessMode') -cne 'member-ssh') { throw '请重新获取本站的成员 SSH 客户端。' }
$server = Get-PdHost $config.serverHost
$sshPort = Get-PdPort $config.sshPort
$teamPort = Get-PdPort $config.teamPort -Service
$pin = $config.tlsPin
if ($pin -isnot [string] -or $pin -cnotmatch '^[0-9a-f]{64}$') { throw '站点证书指纹无效，请取得管理员签发的完整客户端。' }
$identity = Get-PdMemberIdentity -Server $server -SshPort $sshPort -HostKeys $config.sshHostKeys -MemberPublicKey $config.memberPublicKey -MemberKeyPath $key
$tunnel = $null
$relay = $null
try {
    Write-Host ("正在通过 SSH {0}:{1} 打开论文登记台。" -f $server,$sshPort)
    try {
        $tunnel = Open-PdDeviceTunnel -Server $server -SshPort $sshPort -KeyPath $identity.Private -KnownHostsPath $identity.KnownHosts
    } catch {
        $why = $_.Exception
        while ($why -and !$why.Data.Contains('PaperDeskDeviceFailure')) { $why = $why.InnerException }
        if ($why) {
            switch ($why.Data['PaperDeskDeviceFailure']) {
                'network' { throw ($why.Message + ' 请确认已连接内网或站点指定的 VPN，然后重新打开登记台。若仍然失败，请联系管理员。') }
                'auth' { throw '本站已拒绝此成员包。请向管理员获取当前有效的成员 ZIP。' }
            }
        }
        throw
    }
    $relay = New-PdRelay '127.0.0.1' $tunnel.Port $pin -SiteKey "$server/$sshPort/$teamPort"
    $listening = $relay.RunAsync()
    $origin = 'http://127.0.0.1:' + $relay.Port
    if (!(Test-PdEndpoint $origin -Loopback)) { throw ("已连接 SSH，但登记台证书或页面验证失败。"+$relay.LastConnectionFailure) }
    if ($ValidateOnly) { Write-Host '成员 SSH 凭据、站点证书和登记页验证成功。'; return }
    Write-Host '请在浏览器确认个人工号，按回车进入。使用期间保留此窗口。'
    Open-PdBrowser ($origin + '/')
    while (!$listening.Wait(500)) {
        if ($tunnel.HasExited) { throw 'SSH 连接中断。请检查网络，确认已连接内网或站点指定的 VPN 后重新打开。' }
    }
} finally {
    try { if ($relay) { $relay.Dispose() } }
    finally { if ($tunnel) { $tunnel.Dispose() } }
}

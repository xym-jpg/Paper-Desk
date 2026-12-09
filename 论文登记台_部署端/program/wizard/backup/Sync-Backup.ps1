#requires -Version 5.1
[CmdletBinding()]
param([string]$ProfilePath = (Join-Path $PSScriptRoot 'profile.json'), [switch]$WaitForTurn, [ValidateRange(0,65535)][int]$InitialLocalPort=0, [ref]$SyncResult)

$ErrorActionPreference = 'Stop'
$report=[pscustomobject]@{Success=$false;Downloaded=$null;SnapshotCount=$null;Detail=$null}
if ($null -ne $SyncResult){$SyncResult.Value=$report}
Add-Type -AssemblyName System.Security
if (-not ('PaperDeskBackupTransfer' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;

public static class PaperDeskBackupTransfer {
    public static void Get(string url, string pin, string token, string file, long maximum) {
        Uri uri = new Uri(url);
        if (uri.Scheme != "https" || !String.IsNullOrEmpty(uri.UserInfo)) throw new InvalidDataException("需要 HTTPS。");
        HttpWebRequest request = (HttpWebRequest)WebRequest.Create(uri);
        request.Method = "GET"; request.Proxy = null; request.AllowAutoRedirect = false;
        request.KeepAlive = false; request.Timeout = 20000; request.ReadWriteTimeout = 60000;
        request.Host = "localhost:17321";
        request.Headers[HttpRequestHeader.Authorization] = "Bearer " + token;
        request.ServerCertificateValidationCallback = delegate(object s, X509Certificate certificate,
             X509Chain chain, System.Net.Security.SslPolicyErrors errors) {
            if (certificate == null) return false;
            using (var cert = new X509Certificate2(certificate))
            using (var sha = SHA256.Create()) {
                string found = BitConverter.ToString(sha.ComputeHash(cert.RawData)).Replace("-","");
                var now=DateTime.UtcNow;
                return now >= cert.NotBefore.ToUniversalTime() && now <= cert.NotAfter.ToUniversalTime()
                    && found.Equals(pin, StringComparison.OrdinalIgnoreCase);
            }
        };
        using (var response=(HttpWebResponse)request.GetResponse()) {
            long size=response.ContentLength;
            if (response.StatusCode!=HttpStatusCode.OK || size<1 || size>maximum)
                throw new InvalidDataException("备份响应状态或大小异常。");
            using (var body=response.GetResponseStream())
            using (var target=new FileStream(file,FileMode.CreateNew, FileAccess.Write,FileShare.None)) {
                long received=0; byte[] buf=new byte[128*1024]; int n;
                while ((n=body.Read(buf,0,buf.Length))>0) {
                    received+=n;
                    if(received>size) throw new InvalidDataException("下载大小有误。");
                    target.Write(buf,0,n);
                }
                if(received!=size) throw new EndOfStreamException("下载未完成。");
                target.Flush(true);
            }
        }
    }
}
'@
}

function Read-PdJson([string]$Path) {
    return ([IO.File]::ReadAllText($Path,[Text.Encoding]::UTF8) | ConvertFrom-Json)
}

function Write-PdJson([string]$Path,$Value) {
    $temp=$Path+'.'+[Guid]::NewGuid().ToString('N')+'.tmp'
    try {
        [IO.File]::WriteAllText($temp,($Value | ConvertTo-Json -Depth 6),[Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) {[IO.File]::Replace($temp,$Path,[System.Management.Automation.Language.NullString]::Value)}
        else {[IO.File]::Move($temp,$Path)}
    } finally {if ([IO.File]::Exists($temp)){[IO.File]::Delete($temp)}}
}

function Assert-PdDirectory([string]$Path) {
    $dir = [IO.DirectoryInfo]::new($Path)
    while ($null -ne $dir) {
        if ($dir.Exists -and ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "备份路径含目录链接，请改用普通目录：$($dir.FullName)"
        }
        $dir=$dir.Parent
    }
}

function Get-PdStamp([string]$Path) {
    if (-not [IO.File]::Exists($Path)) {return ''}
    $f=[IO.FileInfo]::new($Path)
    if($f.Attributes -band [IO.FileAttributes]::ReparsePoint) {return ''}
    return "$($f.Length)/$($f.LastWriteTimeUtc.Ticks)"
}

function Test-PdArchive([string]$Folder,[string]$Key,[string]$Owner) {
    if (-not [IO.Directory]::Exists($Folder)) {return $false}
    Assert-PdDirectory $Folder
    try {
        $stamp=Read-PdJson (Join-Path $Folder '.verified.json')
        if($stamp.owner -cne $Owner -or $stamp.key -cne $Key -or $stamp.day -notmatch '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'){return $false}
        $names=@('papers.sqlite3',('论文登记台_'+$stamp.day+'.xlsx'),'manifest.json')
        for($i=0;$i -lt 3;$i++) {
            $actual=Get-PdStamp (Join-Path $Folder $names[$i])
            if(-not $actual -or $actual -ne $stamp.clocks[$i]){return $false}
        }
        return $true
    } catch {return $false}
}

function Remove-PdStaging([string]$Parent,[string]$Staging) {
    $absolute=[IO.Path]::GetFullPath($Staging)
    if ([IO.Path]::GetDirectoryName($absolute) -ne [IO.Path]::GetFullPath($Parent) -or
        [IO.Path]::GetFileName($absolute) -notmatch '^[.]download-[0-9a-f]{32}$') {throw '拒绝清理未知目录。'}
    if ([IO.Directory]::Exists($absolute)) {
        Assert-PdDirectory $absolute
        foreach($file in [IO.Directory]::EnumerateFiles($absolute)) {[IO.File]::Delete($file)}
        [IO.Directory]::Delete($absolute,$false)
    }
}

function Sync-PdItem($State, [string]$Base, [string]$Secret, [string]$Key) {
    if($Key -cnotmatch '^(daily/[0-9]{4}-[0-9]{2}-[0-9]{2}|(deploy|retire)/[0-9]{8}T[0-9]{6}Z-[0-9a-f]{10})$'){throw '服务器返回的归档标识有误。'}
    $group,$ticket = $Key.Split('/')
    $parent=Join-Path $State.destination $group
    $folder=Join-Path $parent $ticket
    Assert-PdDirectory $parent
    [void][IO.Directory]::CreateDirectory($parent)
    if(Test-PdArchive $folder $Key $State.owner){return 0}
    $temp=Join-Path $parent ('.download-'+[Guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory($temp)
    try {
        $manifestPath=Join-Path $temp 'manifest.json'
        [PaperDeskBackupTransfer]::Get("$Base/$Key/manifest",$State.pin,$Secret,$manifestPath,32768)
        $m=Read-PdJson $manifestPath
        if($m.owner -cne $State.owner -or $m.format -cne 'paperdesk-native-v1' -or $m.day -cnotmatch '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' -or
           ($group -eq 'daily' -and $m.day -ne $ticket)){throw '归档所有者、种类或日期不匹配。'}
        $xlsx='论文登记台_'+$m.day+'.xlsx'
        if(@($m.sha256.PSObject.Properties).Count -ne 2){throw '归档清单项目异常。'}
        foreach($item in @(@('sqlite','papers.sqlite3'),@('excel',$xlsx))) {
            $expected=$m.sha256.PSObject.Properties[$item[1]].Value
            if($expected -cnotmatch '^[0-9a-f]{64}$'){throw '归档缺少有效校验和。'}
            $destination=Join-Path $temp $item[1]
            [PaperDeskBackupTransfer]::Get("$Base/$Key/$($item[0])",$State.pin,$Secret,$destination,[long]::MaxValue)
            if((Get-FileHash -Algorithm SHA256 -LiteralPath $destination).Hash -ne $expected){throw '下载的备份校验和不符。'}
        }
        $clocks=@(Get-PdStamp (Join-Path $temp 'papers.sqlite3'); Get-PdStamp (Join-Path $temp $xlsx); Get-PdStamp $manifestPath)
        Write-PdJson (Join-Path $temp '.verified.json') @{owner=$State.owner;key=$Key;day=$m.day;clocks=$clocks}
        if([IO.Directory]::Exists($folder)){
            Assert-PdDirectory $folder
            $kept=$folder+'.local-'+[Guid]::NewGuid().ToString('N')
            [IO.Directory]::Move($folder,$kept)
        }
        [IO.Directory]::Move($temp,$folder)
        return 1
    } finally {Remove-PdStaging $parent $temp}
}

function Invoke-PdSync($State,[string]$HomeDir,[string]$EndpointHost,[int]$EndpointPort) {
    $base=[UriBuilder]::new('https',$EndpointHost,$EndpointPort,'/_paperdesk_backup').Uri.AbsoluteUri.TrimEnd('/')
    $clear=[Security.Cryptography.ProtectedData]::Unprotect([Convert]::FromBase64String($State.protected),
                 [Text.Encoding]::UTF8.GetBytes($State.owner),[Security.Cryptography.DataProtectionScope]::CurrentUser)
    try {$secret=[Text.Encoding]::ASCII.GetString($clear)} finally {[Array]::Clear($clear,0,$clear.Length)}
    if ($secret -cnotmatch '^[0-9a-f]{64}$'){throw '备份凭据损坏。'}
    # The process-wide site lock is held while recovering downloads from an interrupted run.
    foreach ($group in @('daily','deploy','retire')) {
        $parent=Join-Path $State.destination $group
        if ([IO.Directory]::Exists($parent)) {
            Assert-PdDirectory $parent
            foreach($stale in [IO.Directory]::EnumerateDirectories($parent,'.download-*')) {
                if([IO.Path]::GetFileName($stale) -cmatch '^[.]download-[0-9a-f]{32}$'){Remove-PdStaging $parent $stale}
            }
        }
    }
    $total=0
    $seen=0
    $after=''
    do {
        $file=Join-Path $HomeDir ('index-'+[Guid]::NewGuid().ToString('N')+'.tmp')
        try {
            $url=if($after){"$Base/index?after=$after"}else{"$Base/index"}
            [PaperDeskBackupTransfer]::Get($url,$State.pin,$secret,$file,1048576)
            $index=Read-PdJson $file
        } finally {if([IO.File]::Exists($file)){[IO.File]::Delete($file)}}
        if($index.owner -cne $State.owner -or $index.version -ne 1 -or $index.items -isnot [Array] -or $index.items.Count -gt 200){throw '服务器索引异常。'}
        foreach($key in $index.items){
            $total+=Sync-PdItem $State $base $secret $key
            $seen++
        }
        $next=[string]$index.next
        if($next -and ($index.items.Count -eq 0 -or $next -cne $index.items[-1] -or [string]::CompareOrdinal($next,$after) -le 0)){
            throw '服务器分页未前进。'
        }
        $after=$next
    } while ($after)
    Write-PdJson (Join-Path $State.destination '同步状态.json') @{ok=$true;at=(Get-Date).ToString('o');downloaded=$total;snapshotCount=$seen}
    Write-Host "服务器备份同步完成。已核对 $seen 份，本次补齐 $total 份，目录：$($State.destination)"
    return [pscustomobject]@{Downloaded=$total;SnapshotCount=$seen}
}

$profileFull=[IO.Path]::GetFullPath($ProfilePath)
$profileFolder=[IO.Path]::GetDirectoryName($profileFull)
$syncLock=$null
$tunnel=$null
$connectionPhase=''
$errorFile=Join-Path $profileFolder 'last-error.json'
$deadline=[DateTime]::UtcNow.AddMinutes(2)
try {
    do {
        try {$syncLock=[IO.File]::Open((Join-Path $profileFolder 'sync.lock'),'OpenOrCreate','ReadWrite','None')}
        catch [IO.IOException] {
            if(-not $WaitForTurn){return}
            if([DateTime]::UtcNow -ge $deadline){throw '上一轮同步仍在运行。已保存本站新入口，稍后可从管理员向导重试本机交付。'}
            Start-Sleep -Milliseconds 500
        }
    } until ($null -ne $syncLock)
    $state=Read-PdJson $profileFull
    if ($State.format -cnotin @('paperdesk-pull-v1','paperdesk-pull-v2') -or $State.owner -cnotmatch '^[0-9a-f]{32}$' -or
        $State.pin -notmatch '^[0-9a-f]{64}$' -or ([int]$State.port -ne 443 -and [int]$State.port -lt 1024) -or [int]$State.port -gt 65535 -or
        [Uri]::CheckHostName($State.serverHost) -eq [UriHostNameType]::Unknown) {throw '管理员备份配置无效。'}
    if ($state.format -ceq 'paperdesk-pull-v1'){
        $transport='direct'
    } else {
        $transport=$state.transport
        if ($transport -cnotin @('ssh','direct')){throw '备份连接模式无效。'}
    }
    $endpointHost=$state.serverHost
    $endpointPort=[int]$state.port
    if ($transport -eq 'ssh') {
        if ([int]$state.sshPort -lt 1 -or [int]$state.sshPort -gt 65535 -or $state.sshUser -cnotmatch '^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}$'){throw 'SSH 备份配置无效。'}
        $endpointHost='127.0.0.1'
        if ($InitialLocalPort){
            $endpointPort=$InitialLocalPort
        } else {
            $connectionPhase='OpeningSsh'
            . (Join-Path $PSScriptRoot 'SshTunnel.ps1')
            $tunnel=Open-PdSshTunnel -Server $state.serverHost -SshPort ([int]$state.sshPort) -UserName $state.sshUser -TeamPort ([int]$state.port) -Batch
            $endpointPort=[int]$tunnel.Port
            if ($endpointPort -lt 1 -or $endpointPort -gt 65535){throw 'SSH 本机转发端口无效。'}
        }
        $connectionPhase='SshConnected'
    } elseif ($InitialLocalPort){throw '当前备份配置没有启用 SSH。'}
    $pull=Invoke-PdSync $state $profileFolder $endpointHost $endpointPort
    $report.Success=$true
    $report.Downloaded=$pull.Downloaded
    $report.SnapshotCount=$pull.SnapshotCount
    if([IO.File]::Exists($errorFile)){[IO.File]::Delete($errorFile)}
} catch {
    $report.Success=$false
    $errorCause=$_.Exception
    $detail='请检查磁盘空间、目录权限和归档完整性。'
    while($null -ne $errorCause){
        if($errorCause -is [Net.WebException]){
            if($errorCause.Status -in @('TrustFailure','SecureChannelFailure')){$detail='备份入口的 TLS 证书未能通过验证，请检查站点配置。'}
            elseif($errorCause.Response -and [int]$errorCause.Response.StatusCode -eq 403){$detail='服务器拒绝备份读取，请核对访问网段与站点登记。'}
            elseif($errorCause.Response){$detail='服务器备份入口未返回可用归档，请检查备份与挂载状态。'}
            elseif($connectionPhase -eq 'SshConnected'){$detail='SSH 隧道内无法连接备份服务，请检查端口转发权限和服务器上的登记台。'}
            else{$detail='无法连接备份入口，请检查内网或 VPN、服务器地址和团队端口。'}
            break
        }
        $errorCause=$errorCause.InnerException
    }
    if($connectionPhase -eq 'OpeningSsh'){
        $detail='请检查内网或 VPN 和 SSH 连通性。定时同步需当前 Windows 账户已核实服务器 SSH 指纹，并能使用现有密钥或 ssh-agent 免交互登录管理员自己的 SSH 账户。只使用密码时，可从管理员向导重试本机交付以手动同步。'
    }
    $report.Detail=$detail
    Write-PdJson $errorFile @{ok=$false;at=(Get-Date).ToString('o');message=$detail}
    throw $detail
} finally {
    try { if ($null -ne $tunnel){Close-PdSshTunnel $tunnel} }
    finally { if($null -ne $syncLock){$syncLock.Dispose()} }
}

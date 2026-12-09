[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ConfigPath,
    [Parameter(Mandatory)][ValidateScript({$_ -eq 443 -or ($_ -ge 1024 -and $_ -le 65535)})][int]$TeamPort,
    [Parameter(Mandatory)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$TlsPin,
    [Parameter(Mandatory)][string[]]$SshHostKeys,
    [Parameter(Mandatory)][string]$MemberKeyPath,
    [Parameter(Mandatory)][string]$MemberPublicKey
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Client-Common.ps1')
. (Join-Path $PSScriptRoot 'MemberIdentity.ps1')
function Get-PdOutputDirectory {
    param($Config)
    $configured = Get-PdOptional $Config 'outputDir'
    $legacy = [IO.Path]::Combine([Environment]::GetFolderPath('MyDocuments'), '论文登记台客户端')
    if ([string]::IsNullOrWhiteSpace($configured) -or $configured -eq $legacy) {
        return 'D:\00Document\07论文\普通用户客户端'
    }
    return $configured
}

function Add-PdFile {
    param($Archive, [string]$Name, [byte[]]$Bytes)
    $entry = $Archive.CreateEntry($Name, [IO.Compression.CompressionLevel]::Optimal)
    $entry.LastWriteTime = [DateTimeOffset]::new(2020,1,1,0,0,0,[TimeSpan]::Zero)
    $stream = $entry.Open()
    try { $stream.Write($Bytes,0,$Bytes.Length) } finally { $stream.Dispose() }
}
$path = (Get-Item -LiteralPath $ConfigPath -ErrorAction Stop).FullName
$config = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
$siteHost = Get-PdHost $config.serverHost
$sshPort = Get-PdPort $config.sshPort
$memberKey = Read-PdMemberKey $MemberKeyPath $MemberPublicKey
$client = [ordered]@{
    accessMode='member-ssh'
    serverHost=$siteHost
    sshPort=$sshPort
    teamPort=$TeamPort
    tlsPin=$TlsPin.ToLowerInvariant()
    sshHostKeys=@(Get-PdDeviceHostKeys $SshHostKeys)
    memberPublicKey=$MemberPublicKey
}
$folder = Get-PdOutputDirectory $config
if ($folder -isnot [string] -or [string]::IsNullOrWhiteSpace($folder)) { throw 'outputDir 必须是用于保存客户端 ZIP 的目录。' }
if (-not [IO.Path]::IsPathRooted($folder)) { $folder = Join-Path ([IO.Path]::GetDirectoryName($path)) $folder }
$folder = [IO.Path]::GetFullPath($folder)
[void][IO.Directory]::CreateDirectory($folder)
$site = $siteHost.Replace(':','_')
if ($site.Length -gt 54) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $digest = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($siteHost)) } finally { $sha.Dispose() }
    $site = $site.Substring(0,40) + '-' + [BitConverter]::ToString($digest).Replace('-','').Substring(0,12).ToLowerInvariant()
}
$stem = 'client-paperdesk-members-{0}-ssh{1}' -f $site,$sshPort
$target = Join-Path $folder ($stem + '.zip')
$temp = Join-Path $folder ('.paperdesk-' + [Guid]::NewGuid().ToString('N') + '.tmp')
Add-Type -AssemblyName System.IO.Compression
try {
    # The ZIP is a group access credential. Apply the admin's ACL before writing its first byte.
    $owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl = [Security.AccessControl.FileSecurity]::new()
    $acl.SetOwner($owner)
    $acl.SetAccessRuleProtection($true,$false)
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($owner,'FullControl','Allow'))
    $file = [IO.FileStream]::new($temp,[IO.FileMode]::CreateNew,[Security.AccessControl.FileSystemRights]::FullControl,
        [IO.FileShare]::None,4096,[IO.FileOptions]::None,$acl)
    try {
        $archive = [IO.Compression.ZipArchive]::new($file,[IO.Compression.ZipArchiveMode]::Create,$true,[Text.Encoding]::UTF8)
        try {
            foreach ($name in @('Open-PaperDesk.cmd','Install.cmd','Client.ps1','Client-Common.ps1','Web-Common.ps1',
                                'MemberIdentity.ps1','DeviceTunnel.ps1','TeamRelay.cs','使用说明.txt')) {
                Add-PdFile $archive $name ([IO.File]::ReadAllBytes((Join-Path $PSScriptRoot $name)))
            }
            Add-PdFile $archive 'member-access.key' $memberKey
            $contents = ($client | ConvertTo-Json -Depth 2) + [Environment]::NewLine
            Add-PdFile $archive 'client.json' ([Text.Encoding]::UTF8.GetBytes($contents))
        } finally { $archive.Dispose() }
    } finally { $file.Dispose() }
    # Move 为不覆盖的原子操作。同一内容复用现有文件，其他版本单独保留。
    $size = (Get-Item -LiteralPath $temp).Length
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $temp).Hash
    $alternate = Join-Path $folder ($stem + '-' + $hash.Substring(0,12).ToLowerInvariant() + '.zip')
    foreach ($candidate in @($target,$alternate)) {
        try {
            [IO.File]::Move($temp,$candidate)
            $target = $candidate
            break
        } catch [IO.IOException] {
            if (-not [IO.File]::Exists($candidate)) { throw }
            if ((Get-Item -LiteralPath $candidate).Length -eq $size -and
                (Get-FileHash -Algorithm SHA256 -LiteralPath $candidate).Hash -eq $hash) {
                $target = $candidate
                break
            }
            if ($candidate -eq $alternate) { throw '同名 ZIP 已存在且内容不同，请选择另一个输出目录。' }
        }
    }
} finally {
    if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
}
Write-Output $target

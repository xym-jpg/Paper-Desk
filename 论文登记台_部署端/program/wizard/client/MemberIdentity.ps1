# Only host public keys and the site TLS pin identify the server.
function Get-PdDeviceHostKeys {
    param([object[]]$Keys)
    if ($null -eq $Keys -or $Keys.Count -lt 1 -or $Keys.Count -gt 12) {
        throw '设备客户端需要服务器在管理 SSH 连接中确认的主机公钥。'
    }
    $allowed = @('ssh-ed25519','ecdsa-sha2-nistp256','ecdsa-sha2-nistp384','ecdsa-sha2-nistp521','ssh-rsa')
    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    foreach ($key in $Keys) {
        if ($key -isnot [string] -or $key.Length -gt 8192 -or $key -cnotmatch '^([a-z0-9-]+) ([A-Za-z0-9+/]+={0,2})\z') {
            throw '服务器主机公钥格式有误。'
        }
        $algorithm = $Matches[1]
        $encoded = $Matches[2]
        if ($algorithm -cnotin $allowed) { throw '服务器主机公钥类型不受支持。' }
        try { $blob = [Convert]::FromBase64String($encoded) } catch { throw '服务器主机公钥的编码有误。' }
        $size = $algorithm.Length
        if ($blob.Length -le $size + 8 -or $blob[0] -ne 0 -or $blob[1] -ne 0 -or $blob[2] -ne 0 -or
            $blob[3] -ne $size -or [Text.Encoding]::ASCII.GetString($blob,4,$size) -cne $algorithm -or
            [Convert]::ToBase64String($blob) -cne $encoded) { throw '服务器主机公钥类型与内容不一致。' }
        if ($algorithm -ceq 'ssh-ed25519' -and ($blob.Length -ne 51 -or
            $blob[15] -ne 0 -or $blob[16] -ne 0 -or $blob[17] -ne 0 -or $blob[18] -ne 32)) {
            throw '服务器 Ed25519 公钥长度不正确。'
        }
        if ($seen.Add($encoded)) { $key }
    }
}

function Get-PdDeviceDigest([string]$Value) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Value))).Replace('-','').ToLowerInvariant() }
    finally { $sha.Dispose() }
}

function New-PdPrivateDirectory([string]$Directory) {
    $owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetOwner($owner)
    $acl.SetAccessRuleProtection($true,$false)
    $inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($owner,'FullControl',$inherit,'None','Allow'))
    $entry = [IO.Directory]::CreateDirectory($Directory,$acl)
    if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '设备凭据目录不能是符号链接或重定向目录。' }
    $entry.SetAccessControl($acl)
}


function Read-PdSshField([IO.BinaryReader]$Reader) {
    $length = [Net.IPAddress]::NetworkToHostOrder($Reader.ReadInt32())
    if ($length -lt 0 -or $length -gt $Reader.BaseStream.Length - $Reader.BaseStream.Position) {
        throw '成员凭据内容不完整。'
    }
    return ,$Reader.ReadBytes($length)
}

function Read-PdMemberKey([string]$Path, [string]$PublicKey) {
    # Parse only the unencrypted, single-key Ed25519 credential issued by this site's member service.
    $expected = @(Get-PdDeviceHostKeys @($PublicKey))
    if ($expected.Count -ne 1 -or !$expected[0].StartsWith('ssh-ed25519 ')) { throw '成员公钥必须为 Ed25519。' }
    $file = Get-Item -LiteralPath $Path -ErrorAction Stop
    if ($file -isnot [IO.FileInfo] -or $file.Length -gt 8192 -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw '成员授权文件格式错误，请重新获取完整的普通客户端。'
    }
    $bytes = [IO.File]::ReadAllBytes($file.FullName)
    $pem = [Text.Encoding]::ASCII.GetString($bytes)
    if ($pem -cnotmatch '\A-----BEGIN OPENSSH PRIVATE KEY-----\r?\n([A-Za-z0-9+/=\r\n]+)\r?\n-----END OPENSSH PRIVATE KEY-----\s*\z') {
        throw '未取得站点签发的 SSH 成员凭据。'
    }
    $envelope = $null
    $keyData = $null
    try {
        $blob = [Convert]::FromBase64String($Matches[1])
        $envelope = [IO.BinaryReader]::new([IO.MemoryStream]::new($blob))
        $magic = [Text.Encoding]::ASCII.GetString($envelope.ReadBytes(15))
        $cipher = [Text.Encoding]::ASCII.GetString((Read-PdSshField $envelope))
        $kdf = [Text.Encoding]::ASCII.GetString((Read-PdSshField $envelope))
        $options = Read-PdSshField $envelope
        $count = [Net.IPAddress]::NetworkToHostOrder($envelope.ReadInt32())
        if ($magic -cne ('openssh-key-v1' + [char]0) -or $cipher -cne 'none' -or $kdf -cne 'none' -or $options.Length -or $count -ne 1) {
            throw '成员凭据封装类型错误。'
        }
        $publicBytes = Read-PdSshField $envelope
        if ('ssh-ed25519 ' + [Convert]::ToBase64String($publicBytes) -cne $PublicKey) { throw '凭据与站点确认的公钥不匹配。' }
        $keyData = [IO.BinaryReader]::new([IO.MemoryStream]::new((Read-PdSshField $envelope)))
        if ($envelope.BaseStream.Position -ne $envelope.BaseStream.Length -or $keyData.ReadInt32() -ne $keyData.ReadInt32()) { throw '凭据校验错误。' }
        $algorithm = [Text.Encoding]::ASCII.GetString((Read-PdSshField $keyData))
        $publicPart = Read-PdSshField $keyData
        $privatePart = Read-PdSshField $keyData
        $comment = [Text.Encoding]::ASCII.GetString((Read-PdSshField $keyData))
        if ($algorithm -cne 'ssh-ed25519' -or $publicPart.Length -ne 32 -or $privatePart.Length -ne 64 -or $comment -cne 'paperdesk-member') {
            throw '需要站点为登记台成员专门签发的密钥。'
        }
        if ([Convert]::ToBase64String($publicPart) -cne [Convert]::ToBase64String($publicBytes,19,32) -or
            [Convert]::ToBase64String($publicPart) -cne [Convert]::ToBase64String($privatePart,32,32)) { throw '公钥校验失败。' }
        $padding = $keyData.BaseStream.Length - $keyData.BaseStream.Position
        if ($padding -gt 8) { throw '凭据尾部错误。' }
        for ($i=1; $i -le $padding; $i++) { if ($keyData.ReadByte() -ne $i) { throw '凭据尾部错误。' } }
    } catch { throw '成员凭据与站点签发记录不匹配，请向管理员取得对应的完整成员包。' }
    finally {
        if ($keyData) { $keyData.Dispose() }
        if ($envelope) { $envelope.Dispose() }
    }
    return ,$bytes
}

function Write-PdMemberFile([string]$Directory, [string]$Name, [byte[]]$Bytes) {
    # The containing directory has a protected user-only ACL. Simultaneous launches publish identical content.
    $path = Join-Path $Directory $Name
    $temp = Join-Path $Directory ('new-' + [Guid]::NewGuid().ToString('N'))
    try {
        if (![IO.File]::Exists($path)) {
            [IO.File]::WriteAllBytes($temp,$Bytes)
            try { [IO.File]::Move($temp,$path) } catch [IO.IOException] { if (![IO.File]::Exists($path)) { throw } }
        }
        if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { throw '本机凭据目录含有重定向文件。' }
        $acl = [IO.File]::GetAccessControl($path)
        $sidType = [Security.Principal.SecurityIdentifier]
        $current = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        if ($acl.GetOwner($sidType).Value -ne $current) { throw '本机成员凭据不属于当前 Windows 用户。' }
        foreach ($rule in $acl.GetAccessRules($true,$true,$sidType)) {
            if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin @($current,'S-1-5-18','S-1-5-32-544')) {
                throw '本机成员凭据的文件权限过宽。'
            }
        }
        if ([IO.FileInfo]::new($path).Length -ne $Bytes.Length -or
            [Convert]::ToBase64String([IO.File]::ReadAllBytes($path)) -cne [Convert]::ToBase64String($Bytes)) {
            throw '本机成员凭据校验失败。'
        }
        return $path
    } finally { [IO.File]::Delete($temp) }
}

function Get-PdMemberIdentity {
    param([string]$Server, [int]$SshPort, [object[]]$HostKeys, [string]$MemberPublicKey, [string]$MemberKeyPath)
    $Server = Get-PdHost $Server
    $SshPort = Get-PdPort $SshPort
    $verified = @(Get-PdDeviceHostKeys $HostKeys)
    $privateBytes = Read-PdMemberKey $MemberKeyPath $MemberPublicKey
    $site = (Get-PdDeviceDigest ("paperdesk-view/$Server/$SshPort/" + $MemberPublicKey)).Substring(0,32)
    $app = Join-Path $env:LOCALAPPDATA 'PaperDesk'
    if ([IO.Directory]::Exists($app) -and ([IO.File]::GetAttributes($app) -band [IO.FileAttributes]::ReparsePoint)) {
        throw '本机登记台凭据目录不能是重定向目录。'
    }
    $keys = Join-Path $app 'MemberKeys'
    $dir = Join-Path $keys $site
    New-PdPrivateDirectory $keys
    New-PdPrivateDirectory $dir
    $private = Write-PdMemberFile $dir 'identity' $privateBytes
    $knownName = if ($SshPort -eq 22) { $Server } else { '[' + $Server + ']:' + $SshPort }
    $entries = (@(foreach ($key in $verified) { $knownName + ' ' + $key }) -join [Environment]::NewLine) + [Environment]::NewLine
    $known = Write-PdMemberFile $dir ('known_hosts-' + (Get-PdDeviceDigest $entries).Substring(0,24)) ([Text.Encoding]::ASCII.GetBytes($entries))
    return [pscustomobject]@{Private=$private; KnownHosts=$known}
}

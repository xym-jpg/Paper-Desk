[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

function Get-RepairOpenSsh {
    $systemDirectory = if ([Environment]::Is64BitOperatingSystem -and -not [Environment]::Is64BitProcess) { 'Sysnative' } else { 'System32' }
    $program = Join-Path $env:SystemRoot ($systemDirectory + '\OpenSSH\ssh.exe')
    if (-not (Test-Path -LiteralPath $program -PathType Leaf)) { throw '未找到系统 OpenSSH 客户端。请在安装了 Windows OpenSSH 客户端的管理员电脑上运行。' }
    $program
}

function Get-RepairDigest([byte[]]$Package) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { ([BitConverter]::ToString($sha.ComputeHash($Package))).Replace('-', '').ToLowerInvariant() } finally { $sha.Dispose() }
}

function Get-RepairCompressedPayload([byte[]]$Package) {
    $buffer = [IO.MemoryStream]::new()
    try {
        $compressor = [IO.Compression.GZipStream]::new($buffer, [IO.Compression.CompressionMode]::Compress, $true)
        try { $compressor.Write($Package, 0, $Package.Length) } finally { $compressor.Dispose() }
        [Convert]::ToBase64String($buffer.ToArray())
    } finally { $buffer.Dispose() }
}

function Get-RemoteRepairCommand([string]$Digest, [string]$Payload) {
    if ($Digest -cnotmatch '^[0-9a-f]{64}$' -or $Payload -cnotmatch '^[A-Za-z0-9+/]+={0,2}\z') { throw '修复包校验值格式错误。' }
    $remote = @'
set -eu
umask 077
[ "$(id -u)" = 0 ] || { echo 'This repair needs the site administrator (root).' >&2; exit 1; }
stage=$(mktemp -d /tmp/paperdesk-ssh-policy-XXXXXXXXXX)
policy="$stage/paperdesk_ssh_policy.py"
report="$stage/report"
trap 'rm -f -- "$policy" "$report"; rmdir -- "$stage"' 0
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
printf '%s' '@PAYLOAD@' | base64 -d | gzip -dc > "$policy"
(cd "$stage" && printf '%s  paperdesk_ssh_policy.py\n' '@HASH@' | sha256sum -c - >&2)
plan_result=0
python3 -I -B "$policy" plan > "$report" || plan_result=$?
cat "$report"
[ "$plan_result" = 0 ] || exit "$plan_result"
[ "$(tail -n 1 "$report")" = 'PAPERDESK_SSH_POLICY_PLAN_OK' ] || { echo 'Missing plan result marker.' >&2; exit 1; }
if grep -qx 'PAPERDESK_SSH_CHANGE=none' "$report"; then exit 10; fi
grep -Eqx 'PAPERDESK_SSH_CHANGE=(required|reload)' "$report" || { echo 'Unexpected change status.' >&2; exit 1; }
printf 'Apply this plan to paperdesk-view? Type APPLY to proceed, or press Enter to cancel: '
IFS= read -r choice || choice=
if [ "$choice" != 'APPLY' ]; then exit 12; fi
apply_result=0
python3 -I -B "$policy" apply > "$report" || apply_result=$?
cat "$report"
[ "$apply_result" = 0 ] || exit "$apply_result"
[ "$(tail -n 1 "$report")" = 'PAPERDESK_SSH_POLICY_APPLY_OK' ] || { echo 'Missing apply result marker.' >&2; exit 1; }
'@
    $remote.Replace('@HASH@', $Digest).Replace('@PAYLOAD@', $Payload).Replace(([string][char]13), '')
}

function ConvertTo-RepairWindowsArg([string]$Value) {
    # Follow the Win32 argv rules for literal quotes and trailing backslashes.
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    '"' + [regex]::Replace($escaped, '(\\+)$', '$1$1') + '"'
}

function New-RepairStartInfo([string]$RemoteCommand, [string]$Server, [int]$Port, [string]$User) {
    $options = @('-t', '-p', [string]$Port, '-o', 'StrictHostKeyChecking=yes', '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no', '-o', 'ConnectTimeout=15', '-o', "Hostname=$Server", "$User@$Server", $RemoteCommand)
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = Get-RepairOpenSsh
    $info.Arguments = ($options | ForEach-Object { ConvertTo-RepairWindowsArg $_ }) -join ' '
    if (($info.FileName.Length + $info.Arguments.Length + 4) -gt 32767) { throw '修复程序超过 Windows 单次 SSH 命令的长度限制。请核实下载包。' }
    $info.UseShellExecute = $false
    # Keep the real console attached for OpenSSH authentication and the server prompt.
    $info
}

function Start-MemberPolicyRepair {
    $root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
    . (Join-Path $root 'program/wizard/client/Client-Common.ps1')
    $profile = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $root 'site.json') | ConvertFrom-Json
    $server = Get-PdHost $profile.serverHost
    $port = Get-PdPort $profile.sshPort
    $user = [string]$profile.sshAdmin
    if ($user -notmatch '^[A-Za-z_][A-Za-z0-9_.-]{0,63}\z') { throw '请在 site.json 中填写有效的 SSH 管理员账号。' }
    $package = [IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'paperdesk_ssh_policy.py'))
    $command = Get-RemoteRepairCommand (Get-RepairDigest $package) (Get-RepairCompressedPayload $package)
    $info = New-RepairStartInfo $command $server $port $user
    Write-Host ('服务器 {0}@{1}（SSH 端口 {2}）。请使用管理员向导已经核实主机指纹的 Windows 账号。' -f $user,$server,$port)
    Write-Host '系统 SSH 将使用已有密钥，或在此窗口提示输入管理员密码。'
    Write-Host '请核对服务器显示的计划。有改动时，输入大写 APPLY 确认，直接按回车取消。'
    $process = [Diagnostics.Process]::Start($info)
    try {
        $process.WaitForExit()
        switch ($process.ExitCode) {
            0  { Write-Host '成员 SSH 策略已修复并通过复核。请返回原管理员向导重新运行「检查并部署」。' }
            10 { Write-Host 'paperdesk-view 的当前策略已通过检查。请返回管理员向导重新运行「检查并部署」。' }
            12 { Write-Host '已取消修改。' }
            default { throw ("SSH 或服务器检查退出（{0}）。请查看上方 SSH 或策略检查的具体提示。" -f $process.ExitCode) }
        }
    } finally { $process.Dispose() }
}

if ($MyInvocation.InvocationName -ne '.') {
    try { Start-MemberPolicyRepair } catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }
    exit 0
}

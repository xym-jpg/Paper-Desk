#requires -Version 5.1
[CmdletBinding()]param([Parameter(Mandatory=$true)][string]$ServerHost,[ValidateRange(0,65535)][int]$Port=0,[string]$Owner='')
$ErrorActionPreference='Stop'
if (-not $Owner -and $Port -ne 443 -and $Port -lt 1024) {throw '请提供已核实的站点标识或团队入口端口。'}
if ($Owner -and $Owner -cnotmatch '^[0-9a-f]{32}$') {throw '站点标识无效。'}
$profiles=Join-Path $env:LOCALAPPDATA 'PaperDesk\BackupSync'
if (-not [IO.Directory]::Exists($profiles)) {Write-Host '当前 Windows 用户没有此站点的备份任务。';return}
function Assert-PlainDirectory([IO.DirectoryInfo]$Dir) {
    while ($null -ne $Dir) {
        if($Dir.Attributes -band [IO.FileAttributes]::ReparsePoint){throw '备份配置涉及目录链接，已暂停清理。'}
        $Dir=$Dir.Parent
    }
}
Assert-PlainDirectory ([IO.DirectoryInfo]::new($profiles))
$matches=@(foreach ($folder in [IO.DirectoryInfo]::new($profiles).EnumerateDirectories()) {
    if($folder.Name -cnotmatch '^[0-9a-f]{32}$' -or ($Owner -and $Owner -cne $folder.Name)){continue}
    Assert-PlainDirectory $folder
    $path=Join-Path $folder.FullName 'profile.json'
    if(-not [IO.File]::Exists($path)){continue}
    if([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint){throw '备份配置文件是链接，已暂停清理。'}
    $state=[IO.File]::ReadAllText($path)|ConvertFrom-Json
    if ($state.format -cnotin @('paperdesk-pull-v1','paperdesk-pull-v2') -or $state.owner -cne $folder.Name){continue}
    # When the server's SSH-authenticated retirement receipt identifies the site, an old
    # address or port in the local task must not prevent its removal.
    if ($Owner -or ($state.serverHost -eq $ServerHost -and [int]$state.port -eq $Port)){$folder}
})
if($matches.Count -eq 0){Write-Host '当前 Windows 用户没有与本次卸载匹配的站点备份任务。';return}
if($matches.Count -gt 1){throw '多个站点使用过相同服务器地址，请按站点标识清理本机备份任务。'}
$dir=$matches[0].FullName
$identity=[Security.Principal.WindowsIdentity]::GetCurrent()
$taskName='PaperDesk-Backup-'+$matches[0].Name+'-'+$identity.User.Value
$runner=Join-Path $dir 'Sync-Backup.ps1'
$profile=Join-Path $dir 'profile.json'
$expected='-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "'+$runner+'" -ProfilePath "'+$profile+'"'
try { $task=Get-ScheduledTask -TaskPath '\' -TaskName $taskName -ErrorAction Stop }
catch { if ($_.CategoryInfo.Category -ne 'ObjectNotFound'){throw};$task=$null }
if($null -ne $task) {
    if($task.Actions.Count -ne 1 -or $task.Actions[0].Arguments -cne $expected -or $task.Actions[0].Execute -ne (Join-Path $PSHOME 'powershell.exe')){
        throw '任务操作与本站备份程序不符，已暂停清理。'
    }
    if($task.State -eq 'Running'){Stop-ScheduledTask -TaskName $taskName -TaskPath '\'}
    Unregister-ScheduledTask -TaskName $taskName -TaskPath '\' -Confirm:$false
}
foreach($name in @('profile.json','Sync-Backup.ps1','SshTunnel.ps1','last-error.json','sync.lock')) {
    $known=Join-Path $dir $name
    if([IO.File]::Exists($known)) {
        if([IO.File]::GetAttributes($known) -band [IO.FileAttributes]::ReparsePoint){throw '备份配置包含链接，已暂停清理。'}
        [IO.File]::Delete($known)
    }
}
if(@([IO.Directory]::EnumerateFileSystemEntries($dir)).Count -eq 0){[IO.Directory]::Delete($dir,$false)}
Write-Host '已移除当前用户的备份任务与本机读取凭据，D 盘已同步的归档可继续使用。'

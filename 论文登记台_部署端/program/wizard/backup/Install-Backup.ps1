#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$ServerHost,
    [Parameter(Mandatory=$true)][ValidateRange(1,65535)][int]$Port,
    [Parameter(Mandatory=$true)][string]$Pin,
    [Parameter(Mandatory=$true)][string]$Owner,
    [Parameter(Mandatory=$true)][string]$Token,
    [string]$Destination='D:\00Document\07论文\服务器论文数据备份',
    [ValidateSet('ssh','direct')][string]$Transport='ssh',
    [ValidateRange(1,65535)][int]$SshPort=22,
    [string]$SshUser='',
    [ValidateRange(0,65535)][int]$InitialLocalPort=0,
    [ref]$EnrollmentResult
)
$ErrorActionPreference='Stop'
$Transport=$Transport.ToLowerInvariant()
$report=[pscustomobject]@{Transport=$Transport;UnattendedVerified=$false;UnattendedDetail=$null;TaskRegistered=$false;RegistrationState='Unconfirmed';SyncAttempted=$false;SyncSucceeded=$false;SnapshotAvailable=$false;Downloaded=$null;SnapshotCount=$null;Destination=$null}
if ($null -ne $EnrollmentResult){$EnrollmentResult.Value=$report}
if(($Port -ne 443 -and $Port -lt 1024) -or $Pin -notmatch '^[a-f0-9]{64}$' -or $Owner -cnotmatch '^[a-f0-9]{32}$' -or
   $Token -cnotmatch '^[a-f0-9]{64}$' -or [Uri]::CheckHostName($ServerHost) -eq [UriHostNameType]::Unknown) {
    throw '备份登记参数无效，请重新运行管理员部署向导。'
}
if ($Transport -eq 'ssh' -and $SshUser -cnotmatch '^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}$'){throw '请填写部署向导中管理员本人的 SSH 用户名。'}
if ($Transport -eq 'direct' -and $InitialLocalPort){throw '直连备份不能使用 SSH 隧道参数。'}
function Assert-LocalFolder([string]$Folder) {
    $dir=[IO.DirectoryInfo]::new($Folder)
    while ($null -ne $dir) {
        if($dir.Exists -and ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "备份目录含目录链接：$($dir.FullName)"
        }
        $dir=$dir.Parent
    }
}
function Set-PrivateFolder([string]$Folder) {
    Assert-LocalFolder $Folder
    [void][IO.Directory]::CreateDirectory($Folder)
    $acl=[Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true,$false)
    foreach($sid in @($identity.User,[Security.Principal.SecurityIdentifier]::new('S-1-5-18'))) {
        $rule=[Security.AccessControl.FileSystemAccessRule]::new($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
        [void]$acl.AddAccessRule($rule)
    }
    [IO.Directory]::SetAccessControl($Folder,$acl)
}
function Publish-File([string]$File,[byte[]]$Bytes) {
    $temp=$File+'.'+[Guid]::NewGuid().ToString('N')+'.tmp'
    try {
        [IO.File]::WriteAllBytes($temp,$Bytes)
        if([IO.File]::Exists($File)) {[IO.File]::Replace($temp,$File,[System.Management.Automation.Language.NullString]::Value)}
        else {[IO.File]::Move($temp,$File)}
    } finally {if([IO.File]::Exists($temp)){[IO.File]::Delete($temp)}}
}
Add-Type -AssemblyName System.Security
$identity=[Security.Principal.WindowsIdentity]::GetCurrent()
$configDir=Join-Path (Join-Path $env:LOCALAPPDATA 'PaperDesk\BackupSync') $Owner
$destRoot=[IO.Path]::GetFullPath($Destination)
if (-not [IO.Directory]::Exists([IO.Path]::GetPathRoot($destRoot))) {throw "备份目标磁盘未挂载：$destRoot"}
$siteDir=Join-Path $destRoot ('站点-'+$Owner.Substring(0,12))
Set-PrivateFolder $configDir
$report.Destination=$siteDir
Set-PrivateFolder $siteDir
$runner=Join-Path $configDir 'Sync-Backup.ps1'
$profileFile=Join-Path $configDir 'profile.json'
Publish-File $runner ([IO.File]::ReadAllBytes((Join-Path $PSScriptRoot 'Sync-Backup.ps1')))
if ($Transport -eq 'ssh') {
    $helper=Join-Path (Split-Path -Parent $PSScriptRoot) 'client\SshTunnel.ps1'
    Publish-File (Join-Path $configDir 'SshTunnel.ps1') ([IO.File]::ReadAllBytes($helper))
}
$clear=[Text.Encoding]::ASCII.GetBytes($Token)
try {
    $encrypted=[Security.Cryptography.ProtectedData]::Protect($clear,[Text.Encoding]::ASCII.GetBytes($Owner),[Security.Cryptography.DataProtectionScope]::CurrentUser)
} finally {[Array]::Clear($clear,0,$clear.Length)}
$Token=$null
$state=@{format='paperdesk-pull-v2';transport=$Transport;owner=$Owner;pin=$Pin.ToLowerInvariant();port=$Port;serverHost=$ServerHost;destination=$siteDir;protected=[Convert]::ToBase64String($encrypted)}
if ($Transport -eq 'ssh'){$state.sshPort=$SshPort;$state.sshUser=$SshUser}
Publish-File $profileFile ([Text.Encoding]::UTF8.GetBytes(($state|ConvertTo-Json -Compress)))
$taskName='PaperDesk-Backup-'+$Owner+'-'+$identity.User.Value
$shell=Join-Path $PSHOME 'powershell.exe'
$arguments='-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "'+$runner+'" -ProfilePath "'+$profileFile+'"'
try {
    $action=New-ScheduledTaskAction -Execute $shell -Argument $arguments
    $logon=New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
    $hour=New-ScheduledTaskTrigger -Once -At (Get-Date).AddHours(1) -RepetitionInterval (New-TimeSpan -Hours 1)
    $settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
    $principal=New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
    [void](Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($logon,$hour) -Settings $settings -Principal $principal -Force)
    $report.RegistrationState='Registered'
} catch {
    # A previous registration can still use the freshly written profile.
    $old=$null
    try { $old=Get-ScheduledTask -TaskPath '\' -TaskName $taskName -ErrorAction Stop }
    catch { if ($_.CategoryInfo.Category -eq 'ObjectNotFound'){$report.RegistrationState='Missing'} }
    $same=$null -ne $old -and $old.State -in @('Ready','Running','Queued') -and $old.Actions.Count -eq 1 -and
        $old.Actions[0].Execute -eq $shell -and $old.Actions[0].Arguments -ceq $arguments -and
        $old.Principal.UserId -in @($identity.Name,$identity.User.Value) -and
        $old.Principal.LogonType -eq 'Interactive' -and $old.Settings.StartWhenAvailable
    if ($same) {
        $logon=@($old.Triggers|Where-Object {$_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' -and $_.Enabled -and $_.UserId -in @($identity.Name,$identity.User.Value)})
        $hour=@($old.Triggers|Where-Object {$_.CimClass.CimClassName -eq 'MSFT_TaskTimeTrigger' -and $_.Enabled -and $_.Repetition.Interval -eq 'PT1H'})
        $same=$logon.Count -gt 0 -and $hour.Count -gt 0
    }
    if (-not $same){throw 'Windows 未能登记或确认当前用户的备份计划。请检查任务计划程序和当前用户权限，再重试本机交付。'}
    $report.RegistrationState='Existing'
}
$report.TaskRegistered=$true
Write-Host '已确认管理员备份计划，登录后及每小时补齐备份。'
$report.SyncAttempted=$true
$first=$null
if ($InitialLocalPort) {
    try { & $runner -ProfilePath $profileFile -WaitForTurn -InitialLocalPort $InitialLocalPort -SyncResult ([ref]$first) }
    catch {Write-Host '通过本次管理员隧道的备份拉取未完成，正在检查计划任务使用的连接。'}
}
# Exercise the same connection settings and credentials as the actual scheduled run.
$automatic=$null
try { & $runner -ProfilePath $profileFile -WaitForTurn -SyncResult ([ref]$automatic) }
catch { }
$picked=if($automatic -and $automatic.Success){$automatic}else{$first}
if ($picked -and $picked.Success) {
    $report.SyncSucceeded=$true
    $report.SnapshotCount=$picked.SnapshotCount
    $report.SnapshotAvailable=$picked.SnapshotCount -gt 0
    $report.Downloaded=$picked.Downloaded
    if ($first -and $first.Success -and $automatic -and $automatic.Success){$report.Downloaded+=$first.Downloaded}
}
if ($automatic -and $automatic.Success) {
    $report.UnattendedVerified=$true
    Write-Host '已通过计划任务使用的连接完成本机备份核验。'
} else {
    $reason=if ($automatic -and $automatic.Detail){$automatic.Detail}else{'请检查当前 Windows 用户的备份目录和同步程序。'}
    $report.UnattendedDetail=$reason
    if ($report.SyncSucceeded){throw ('本次管理员隧道备份已完成；计划任务已登记，自动连接尚未验证。'+$reason)}
    throw ('备份计划已登记，本次同步未成功。任务将在下次登录或每小时重试。'+$reason)
}

#Requires -Version 5.1
[CmdletBinding()]
param([Parameter(Mandatory=$true)][ValidateSet('Deploy','Finish','Uninstall')][string]$Action)
$ErrorActionPreference = 'Stop'

try {
    $settings = Join-Path (Split-Path -Parent $PSScriptRoot) 'site.json'
    $profile = Get-Content -Raw -Encoding UTF8 -LiteralPath $settings | ConvertFrom-Json
    $target = '{0}@{1}（SSH 端口 {2}）' -f $profile.sshAdmin,$profile.serverHost,$profile.sshPort
    switch ($Action) {
        'Deploy' {
            Write-Host "在 $target 部署论文登记台，服务器安装目录为 /home/Paper_Registration。"
            Write-Host '部署后将生成一个普通用户客户端 ZIP，验证成员访问，并核对本机备份。'
        }
        'Finish' { Write-Host "重新读取 $target 的站点配置，生成或复用普通用户客户端，验证成员访问，并核对本机备份。" }
        'Uninstall' {
            Write-Host "将卸载 $target 的论文登记台服务。所有成员的访问都会中断。服务器保留论文、附件和配置。"
            if ((Read-Host '输入 UNINSTALL 确认，直接回车取消') -cne 'UNINSTALL') {
                Write-Host '已取消卸载。'
                exit 0
            }
        }
    }
    $worker = Join-Path $PSScriptRoot 'wizard\admin\AdminWorker.ps1'
    & $worker -Action $Action -ConfigPath $settings
    $code = $LASTEXITCODE
    if ($code -isnot [int]) { throw '未取得管理员操作退出码，请查看上方结果。' }
    if ($code -eq 3) { Write-Warning '服务器操作已返回，本机交付还有待办。请按上方提示核对客户端或备份结果。' }
    exit $code
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}

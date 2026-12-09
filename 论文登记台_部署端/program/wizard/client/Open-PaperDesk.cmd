@echo off
setlocal DisableDelayedExpansion
rem Check inherited policy before selecting the launch mode for the bundled script.
set "PAPERDESK_PS_POLICY="
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "$ErrorActionPreference='Stop'; $managed=(Get-ExecutionPolicy -Scope MachinePolicy) -ne 'Undefined' -or (Get-ExecutionPolicy -Scope UserPolicy) -ne 'Undefined'; $active=@(Get-ExecutionPolicy -List | Where-Object { $_.ExecutionPolicy -ne 'Undefined' }); $strict=@($active | Where-Object { $_.ExecutionPolicy -in 'AllSigned','Restricted' }); if (-not $managed -and $strict.Count -eq 0 -and ($active.Count -eq 0 -or (Get-ExecutionPolicy) -eq 'RemoteSigned')) { exit 42 }"
if "%ERRORLEVEL%"=="42" set "PAPERDESK_PS_POLICY=-ExecutionPolicy Bypass"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile %PAPERDESK_PS_POLICY% -File "%~dp0Client.ps1" -Mode Employee
set "PAPERDESK_RC=%ERRORLEVEL%"
if not "%PAPERDESK_RC%"=="0" pause
exit /b %PAPERDESK_RC%

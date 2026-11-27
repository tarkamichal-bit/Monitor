#requires -version 5.1
# PC Monitor - deinstalacja: zadania autostartu, reguła zapory, skróty; opcjonalnie dane i LibreHardwareMonitor.
$ErrorActionPreference = 'Continue'

$me = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal($me)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    try { Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"") } catch {}
    exit
}

$Base = Join-Path $env:LOCALAPPDATA 'PCMonitor'
foreach ($t in @('PC Monitor - serwer', 'PC Monitor - LibreHardwareMonitor')) {
    Stop-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $t -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "usunięto zadanie: $t"
}
Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*pcmon.py*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*tray.ps1*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-NetFirewallRule -DisplayName 'PC Monitor 8787' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
Write-Host "usunięto regułę zapory"
$desktop = [Environment]::GetFolderPath('Desktop')
$startMenu = [Environment]::GetFolderPath('Programs')
Remove-Item (Join-Path $desktop 'PC Monitor.url'), (Join-Path $desktop 'PC Monitor.lnk'), (Join-Path $startMenu 'PC Monitor.lnk'), (Join-Path $desktop 'PC Monitor - dostep z sieci.txt') -Force -ErrorAction SilentlyContinue
Write-Host "usunięto skróty z pulpitu i menu Start (ikonę na pasku zadań odepnij ręcznie: prawy klik -> Odepnij)"

$ans = Read-Host "Usunąć też historię zużycia energii i LibreHardwareMonitor z $Base ? (T/N)"
if ($ans -match '^[TtYy]') {
    Get-Process -Name 'LibreHardwareMonitor' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -like "$Base*" } | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
    Remove-Item $Base -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "usunięto $Base"
} else {
    Write-Host "dane zostawione w $Base"
}
Write-Host ""
Write-Host "Python nie został odinstalowany (może go używać coś innego)." -ForegroundColor DarkGray
Read-Host "Enter aby zamknąć" | Out-Null

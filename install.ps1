#requires -version 5.1
<#
  PC Monitor - instalator / aktualizator (Windows 10/11, Windows PowerShell 5.1+)

  Co robi (wszystko automatycznie, można uruchamiać wielokrotnie - drugi raz = aktualizacja):
    1. Kopiuje aplikację do %LOCALAPPDATA%\PCMonitor\app (dane i token zostają nietknięte)
    2. Instaluje Pythona 3.13 przez winget, jeśli brak Pythona >= 3.9
    3. Pobiera LibreHardwareMonitor (GitHub, najnowsze wydanie) i włącza jego Remote Web Server
    4. Dodaje autostart przy logowaniu (Harmonogram zadań; LHM z uprawnieniami admina bez okna UAC)
    5. Otwiera port 8787 w zaporze (tylko sieć prywatna + lokalna podsieć)
    6. Uruchamia wszystko, tworzy skrót z ikoną (pulpit + menu Start) i otwiera dashboard

  Uruchom: dwuklik INSTALUJ.bat   (albo: powershell -ExecutionPolicy Bypass -File install.ps1)
  Parametr -LocalOnly: bez dostępu z sieci (bez reguły zapory i bez tokenu).
#>
param(
    [string]$ForUser = "",
    [switch]$LocalOnly
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'      # w PS 5.1 pasek postępu bardzo spowalnia Invoke-WebRequest
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$Port        = 8787
$LhmPort     = 8085
$TaskLhm     = 'PC Monitor - LibreHardwareMonitor'
$TaskSrv     = 'PC Monitor - serwer'
$FwRuleName  = "PC Monitor $Port"
$ShortcutName = 'PC Monitor.lnk'
$Src         = $PSScriptRoot
$Base        = Join-Path $env:LOCALAPPDATA 'PCMonitor'
$AppDir      = Join-Path $Base 'app'
$LhmDir      = Join-Path $Base 'LibreHardwareMonitor'

function Step([string]$t) { Write-Host ""; Write-Host "==> $t" -ForegroundColor Cyan }
function Ok([string]$t)   { Write-Host "    OK  $t" -ForegroundColor Green }
function Warn([string]$t) { Write-Host "    !!  $t" -ForegroundColor Yellow }

# ------------------------------------------------------------------ 0. uprawnienia administratora
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal($me)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "Potrzebne uprawnienia administratora - potwierdź okno UAC..." -ForegroundColor Yellow
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-ForUser', "`"$($me.Name)`"")
    if ($LocalOnly) { $argList += '-LocalOnly' }
    try {
        Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $argList -Wait
    } catch {
        Write-Host "Anulowano - instalacja wymaga uprawnień administratora." -ForegroundColor Red
        Read-Host "Enter aby zamknąć" | Out-Null
    }
    exit
}
if (-not $ForUser) { $ForUser = $me.Name }

# ------------------------------------------------------------------ funkcje pomocnicze
function Test-PythonExe([string]$exe) {
    if (-not $exe -or -not (Test-Path $exe)) { return $false }
    if ($exe -like '*\WindowsApps\*') { return $false }          # atrapa ze Sklepu Microsoft
    try {
        $out = & $exe -c "import sys; print(sys.version_info >= (3, 9))" 2>$null
        return ($out -eq 'True')
    } catch { return $false }
}

function Find-Python {
    $cands = New-Object System.Collections.Generic.List[string]
    $py = Get-Command 'py.exe' -ErrorAction SilentlyContinue
    if ($py) {
        try { $p = & $py.Source -3 -c "import sys; print(sys.executable)" 2>$null; if ($p) { $cands.Add($p.Trim()) } } catch {}
    }
    $pyth = Get-Command 'python.exe' -All -ErrorAction SilentlyContinue
    foreach ($c in $pyth) { $cands.Add($c.Source) }
    $roots = @((Join-Path $env:LOCALAPPDATA 'Programs\Python'), $env:ProgramFiles)
    foreach ($r in $roots) {
        if ($r -and (Test-Path $r)) {
            Get-ChildItem -Path $r -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending |
                ForEach-Object { $cands.Add((Join-Path $_.FullName 'python.exe')) }
        }
    }
    foreach ($c in $cands) {
        if (Test-PythonExe $c) {
            $w = Join-Path (Split-Path $c) 'pythonw.exe'
            if (Test-Path $w) { return @{ Python = $c; PythonW = $w } }
        }
    }
    return $null
}

function Find-LhmExe {
    $proc = Get-Process -Name 'LibreHardwareMonitor' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($proc -and $proc.Path) { return $proc.Path }
    $roots = @($LhmDir,
               (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'),
               (Join-Path $env:ProgramFiles 'WinGet\Packages'),
               $env:ProgramFiles, ${env:ProgramFiles(x86)})
    foreach ($r in $roots) {
        if ($r -and (Test-Path $r)) {
            $f = Get-ChildItem -Path $r -Recurse -Filter 'LibreHardwareMonitor.exe' -ErrorAction SilentlyContinue -Depth 4 |
                 Select-Object -First 1
            if ($f) { return $f.FullName }
        }
    }
    return $null
}

function Wait-Http([string]$url, [int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 2
            if ($r.StatusCode -eq 200) { return $true }
        } catch {}
        Start-Sleep -Milliseconds 700
    }
    return $false
}

function Set-LhmConfig([string]$exe) {
    # Klucze z LibreHardwareMonitor.Windows.Forms/UI/MainForm.cs; plik = <exe>.config (PersistentSettings.cs)
    $cfgPath = [IO.Path]::ChangeExtension($exe, '.config')
    $xml = New-Object System.Xml.XmlDocument
    if (Test-Path $cfgPath) {
        try { $xml.Load($cfgPath) } catch { $xml = New-Object System.Xml.XmlDocument }
    }
    if (-not $xml.DocumentElement) {
        $xml.AppendChild($xml.CreateXmlDeclaration('1.0', 'utf-8', $null)) | Out-Null
        $xml.AppendChild($xml.CreateElement('configuration')) | Out-Null
    }
    $app = $xml.DocumentElement.SelectSingleNode('appSettings')
    if (-not $app) { $app = $xml.DocumentElement.AppendChild($xml.CreateElement('appSettings')) }

    $set = {
        param([string]$key, [string]$value, [bool]$onlyIfMissing)
        $node = $app.SelectSingleNode("add[@key='$key']")
        if ($node) {
            if (-not $onlyIfMissing -or $node.GetAttribute('value') -eq '?') { $node.SetAttribute('value', $value) }
        } else {
            $n = $xml.CreateElement('add'); $n.SetAttribute('key', $key); $n.SetAttribute('value', $value)
            $app.AppendChild($n) | Out-Null
        }
    }
    & $set 'runWebServerMenuItem' 'true'  $false     # Remote Web Server -> Run
    & $set 'listenerPort'         "$LhmPort" $true   # zostaw port, jeśli użytkownik ustawił inny
    & $set 'listenerIp'           '127.0.0.1' $true  # tylko lokalnie (PC Monitor czyta z localhost)
    & $set 'startMinMenuItem'     'true'  $false     # start zminimalizowany
    & $set 'minTrayMenuItem'      'true'  $false     # minimalizuj do zasobnika
    & $set 'minCloseMenuItem'     'true'  $false     # zamknięcie okna = do zasobnika
    $xml.Save($cfgPath)

    $port = $app.SelectSingleNode("add[@key='listenerPort']").GetAttribute('value')
    return [int]$port
}

# ------------------------------------------------------------------ główna część
try {
    Write-Host "PC Monitor - instalacja dla użytkownika $ForUser" -ForegroundColor White

    # 1. zatrzymaj starą wersję
    Step "Zatrzymuję poprzednią wersję (jeśli działa)"
    Stop-ScheduledTask -TaskName $TaskSrv -ErrorAction SilentlyContinue
    Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*pcmon.py*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*tray.ps1*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Ok "gotowe"

    # 2. kopiuj aplikację (bez katalogu data - historia i token zostają)
    Step "Kopiuję aplikację do $AppDir"
    foreach ($req in @('pcmon.py', 'breakdown.py')) {
        if (-not (Test-Path (Join-Path $Src $req))) { throw "Nie znaleziono $req obok install.ps1 ($Src)." }
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $AppDir 'static') | Out-Null
    Copy-Item -Path (Join-Path $Src 'pcmon.py') -Destination $AppDir -Force
    Copy-Item -Path (Join-Path $Src 'breakdown.py') -Destination $AppDir -Force
    Copy-Item -Path (Join-Path $Src 'static\index.html') -Destination (Join-Path $AppDir 'static') -Force
    foreach ($f in @('uruchom.pyw', 'tray.ps1', 'pcmonitor.ico', 'README.md', 'install.ps1', 'uninstall.ps1', 'INSTALUJ.bat', 'ODINSTALUJ.bat')) {
        $p = Join-Path $Src $f
        if (Test-Path $p) { Copy-Item -Path $p -Destination $AppDir -Force }
    }
    Ok "skopiowano"

    # 3. Python
    Step "Python 3"
    $py = Find-Python
    if (-not $py) {
        $winget = Get-Command 'winget.exe' -ErrorAction SilentlyContinue
        if (-not $winget) { throw "Brak Pythona i brak winget. Zainstaluj Pythona 3 z https://www.python.org/downloads/ i uruchom instalator ponownie." }
        Write-Host "    instaluję Python 3.13 przez winget (1-3 min)..."
        & $winget.Source install -e --id Python.Python.3.13 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
        $py = Find-Python
        if (-not $py) { throw "Python zainstalowany, ale nie znaleziono python.exe. Uruchom instalator jeszcze raz (albo zrestartuj komputer)." }
    }
    Ok $py.Python

    # 4. LibreHardwareMonitor
    Step "LibreHardwareMonitor (czujniki temperatury i mocy)"
    $lhmExe = Find-LhmExe
    if (-not $lhmExe) {
        $downloaded = $false
        try {
            Write-Host "    pobieram najnowsze wydanie z GitHub..."
            $rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest' -Headers @{ 'User-Agent' = 'pcmon-installer' }
            $zips = @($rel.assets | Where-Object { $_.name -like '*.zip' })
            # preferuj build .NET Framework 4.x (wbudowany w Windows 10/11 - bez doinstalowywania runtime)
            $asset = $zips | Where-Object { $_.name -match 'net4|net472|netfx' } | Select-Object -First 1
            if (-not $asset -and $zips.Count -eq 1) { $asset = $zips[0] }
            if ($asset) {
                $zip = Join-Path $env:TEMP $asset.name
                Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zip -UseBasicParsing
                New-Item -ItemType Directory -Force -Path $LhmDir | Out-Null
                Expand-Archive -Path $zip -DestinationPath $LhmDir -Force
                Remove-Item $zip -Force -ErrorAction SilentlyContinue
                Get-ChildItem -Path $LhmDir -Recurse -File | Unblock-File
                Write-Host "    wersja $($rel.tag_name) ($($asset.name))"
                $downloaded = $true
            }
        } catch { Warn "pobieranie z GitHub nie powiodło się: $($_.Exception.Message)" }
        if (-not $downloaded) {
            $winget = Get-Command 'winget.exe' -ErrorAction SilentlyContinue
            if ($winget) {
                Write-Host "    instaluję przez winget..."
                & $winget.Source install -e --id LibreHardwareMonitor.LibreHardwareMonitor --silent --accept-package-agreements --accept-source-agreements | Out-Host
            }
        }
        $lhmExe = Find-LhmExe
    }
    if (-not $lhmExe) {
        Warn "Nie udało się zainstalować LibreHardwareMonitor - będzie tylko obciążenie CPU (bez temperatur i mocy)."
    } else {
        Ok $lhmExe
        # LHM zapisuje konfigurację przy zamykaniu - zamknij go PRZED zmianą pliku .config
        Get-Process -Name 'LibreHardwareMonitor' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 800
        $LhmPort = Set-LhmConfig $lhmExe
        Ok "Remote Web Server włączony: http://127.0.0.1:$LhmPort/data.json"
    }

    # 5. konfiguracja PC Monitor (adres LHM)
    $dataDir = Join-Path $AppDir 'data'
    New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
    $cfgFile = Join-Path $dataDir 'config.json'
    $cfg = @{}
    if (Test-Path $cfgFile) {
        try { (Get-Content $cfgFile -Raw -Encoding UTF8 | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $cfg[$_.Name] = $_.Value } } catch {}
    }
    $cfg['lhm_url'] = "http://127.0.0.1:$LhmPort/data.json"
    $json = $cfg | ConvertTo-Json -Depth 3
    [IO.File]::WriteAllText($cfgFile, $json, (New-Object System.Text.UTF8Encoding($false)))

    # dane dla skrótu uruchamiającego (uruchom.pyw)
    $launcher = @{ lhm = $(if ($lhmExe) { $lhmExe } else { '' }); server_args = @($(if ($LocalOnly) { @() } else { @('--remote') })) }
    [IO.File]::WriteAllText((Join-Path $dataDir 'launcher.json'), ($launcher | ConvertTo-Json -Depth 3), (New-Object System.Text.UTF8Encoding($false)))

    # 6. autostart (Harmonogram zadań)
    Step "Autostart przy logowaniu"
    $settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
    $trigger   = New-ScheduledTaskTrigger -AtLogOn -User $ForUser
    if ($lhmExe) {
        $prinAdm = New-ScheduledTaskPrincipal -UserId $ForUser -LogonType Interactive -RunLevel Highest
        $actLhm  = New-ScheduledTaskAction -Execute $lhmExe -WorkingDirectory (Split-Path $lhmExe)
        Register-ScheduledTask -TaskName $TaskLhm -Action $actLhm -Trigger $trigger -Principal $prinAdm -Settings $settings -Description 'Czujniki dla PC Monitor (uprawnienia administratora, bez okna UAC)' -Force | Out-Null
        Ok "$TaskLhm"
    }
    $srvArgs = "`"$(Join-Path $AppDir 'pcmon.py')`""
    if (-not $LocalOnly) { $srvArgs += ' --remote' }
    $prinUsr = New-ScheduledTaskPrincipal -UserId $ForUser -LogonType Interactive -RunLevel Limited
    $actSrv  = New-ScheduledTaskAction -Execute $py.PythonW -Argument $srvArgs -WorkingDirectory $AppDir
    Register-ScheduledTask -TaskName $TaskSrv -Action $actSrv -Trigger $trigger -Principal $prinUsr -Settings $settings -Description 'PC Monitor - serwer dashboardu' -Force | Out-Null
    Ok "$TaskSrv"

    # 7. zapora + profil sieci
    if (-not $LocalOnly) {
        Step "Zapora Windows: port $Port (sieć prywatna, lokalna podsieć)"
        Get-NetFirewallRule -DisplayName $FwRuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
        New-NetFirewallRule -DisplayName $FwRuleName -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -Profile Private -RemoteAddress LocalSubnet | Out-Null
        Ok "reguła '$FwRuleName' dodana"
        $public = @(Get-NetConnectionProfile -ErrorAction SilentlyContinue | Where-Object { $_.NetworkCategory -eq 'Public' })
        foreach ($n in $public) {
            Warn "Sieć '$($n.Name)' jest oznaczona jako PUBLICZNA - wtedy inne komputery nie połączą się z PC Monitor."
            $ans = Read-Host "    Czy to Twoja sieć domowa i zmienić ją na PRYWATNĄ? (T/N)"
            if ($ans -match '^[TtYy]') {
                Set-NetConnectionProfile -InterfaceIndex $n.InterfaceIndex -NetworkCategory Private
                Ok "sieć '$($n.Name)' ustawiona jako prywatna"
            }
        }
    }

    # 8. start
    Step "Uruchamiam"
    if ($lhmExe) {
        Start-ScheduledTask -TaskName $TaskLhm
        if (Wait-Http "http://127.0.0.1:$LhmPort/data.json" 40) { Ok "LibreHardwareMonitor odpowiada" }
        else { Warn "LibreHardwareMonitor nie odpowiada na porcie $LhmPort - otwórz go z zasobnika i sprawdź Options -> Remote Web Server -> Run" }
    }
    Start-ScheduledTask -TaskName $TaskSrv
    if (Wait-Http "http://127.0.0.1:$Port/api/ping" 30) { Ok "PC Monitor działa: http://127.0.0.1:$Port/" }
    else { throw "PC Monitor nie wystartował - zobacz log: $(Join-Path $dataDir 'pcmon.log')" }

    # 9. skróty z ikoną (pulpit + menu Start) + dane dostępu z sieci
    Step "Skróty z ikoną"
    $desktop   = [Environment]::GetFolderPath('Desktop')
    $startMenu = [Environment]::GetFolderPath('Programs')          # menu Start -> Programy (bieżący użytkownik)
    Remove-Item (Join-Path $desktop 'PC Monitor.url') -Force -ErrorAction SilentlyContinue   # stary skrót z v1
    $wsh = New-Object -ComObject WScript.Shell
    foreach ($dir in @($desktop, $startMenu)) {
        $lnkPath = Join-Path $dir $ShortcutName
        $lnk = $wsh.CreateShortcut($lnkPath)
        $lnk.TargetPath       = $py.PythonW                          # pythonw = bez okna konsoli
        $lnk.Arguments        = "`"$(Join-Path $AppDir 'uruchom.pyw')`""
        $lnk.WorkingDirectory = $AppDir
        $lnk.IconLocation     = "$(Join-Path $AppDir 'pcmonitor.ico'),0"
        $lnk.Description      = 'Uruchom PC Monitor i otwórz dashboard'
        $lnk.Save()
        Ok $lnkPath
    }

    if (-not $LocalOnly) {
        Start-Sleep -Seconds 1
        $tok = ''
        try { $tok = (Get-Content $cfgFile -Raw -Encoding UTF8 | ConvertFrom-Json).access_token } catch {}
        $ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                 Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.PrefixOrigin -ne 'WellKnown' } |
                 Select-Object -ExpandProperty IPAddress)
        $lines = @("PC Monitor - dostęp z innego komputera w tej samej sieci", "",
                   "Otwórz w przeglądarce na drugim komputerze / telefonie:")
        foreach ($ip in $ips) { $lines += "   http://$($ip):$Port/?token=$tok" }
        $lines += @("", "Token: $tok", "",
                    "Z konsoli (na komputerze z Pythonem i pcmon.py):",
                    "   python pcmon.py --query $(if ($ips) { $ips[0] } else { 'IP' }):$Port --token $tok", "",
                    "JSON (np. Power Automate / PowerShell):",
                    "   Invoke-RestMethod `"http://$(if ($ips) { $ips[0] } else { 'IP' }):$Port/api/summary?token=$tok`"")
        $txt = Join-Path $desktop 'PC Monitor - dostep z sieci.txt'
        [IO.File]::WriteAllLines($txt, $lines, (New-Object System.Text.UTF8Encoding($true)))
        Ok $txt
        Write-Host ""
        $lines | ForEach-Object { Write-Host "    $_" -ForegroundColor White }
    }

    Start-Process "http://127.0.0.1:$Port/"
    Write-Host ""
    Write-Host "GOTOWE. PC Monitor i LibreHardwareMonitor będą startować same po zalogowaniu." -ForegroundColor Green
    Write-Host "Aktualizacja: pobierz nową wersję i uruchom INSTALUJ.bat ponownie (historia zostaje)." -ForegroundColor Green
    Write-Host "Ustaw jeszcze cenę prądu: dashboard -> Ustawienia." -ForegroundColor Green
    Write-Host ""
    Write-Host "IKONA NA PASKU ZADAŃ (Windows nie pozwala programom przypinać jej samodzielnie):" -ForegroundColor Yellow
    Write-Host "    Start -> wpisz 'PC Monitor' -> prawy klik -> 'Przypnij do paska zadań'" -ForegroundColor Yellow
    Write-Host ""
    Write-Host "POBÓR OBOK ZEGARA/BATERII: Windows 11 chowa nowe ikony pod strzałką ^ przy zegarze." -ForegroundColor Yellow
    Write-Host "    Ustawienia -> Personalizacja -> Pasek zadań -> Inne ikony zasobnika systemowego -> 'PC Monitor' / 'Windows PowerShell': Włącz" -ForegroundColor Yellow
    Write-Host "    (albo przeciągnij ikonę z liczbą spod strzałki ^ na pasek)" -ForegroundColor Yellow
    Write-Host "ZAMKNIĘCIE: prawy klik na ikonie z liczbą -> 'Zatrzymaj PC Monitor' (wróci po zalogowaniu lub kliknięciu ikony PC Monitor)." -ForegroundColor Yellow
}
catch {
    Write-Host ""
    Write-Host "BŁĄD: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "Linia: $($_.InvocationInfo.ScriptLineNumber)" -ForegroundColor DarkGray
}
Write-Host ""
Read-Host "Enter aby zamknąć" | Out-Null

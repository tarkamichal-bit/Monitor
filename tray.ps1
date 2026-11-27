#requires -version 5.1
<#
  PC Monitor - ikona w zasobniku (obok zegara/baterii) z bieżącym poborem w W.
  Uruchamiana automatycznie przez pcmon.py (Windows). Podwójny klik = dashboard,
  prawy klik = menu (Otwórz dashboard / Zatrzymaj PC Monitor).
  Kończy się sama, gdy serwer PC Monitor nie odpowiada przez 15 s (program zatrzymany).
#>
param([int]$Port = 8787)

$ErrorActionPreference = 'Stop'

# tylko jedna ikona na raz; nowa kopia czeka max 20 s, aż stara się zamknie
$mutex = New-Object System.Threading.Mutex($false, 'Local\PCMonitorTray')
$owned = $false
try { $owned = $mutex.WaitOne(20000) } catch [System.Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) { exit }

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -Namespace PCMon -Name Native -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool DestroyIcon(System.IntPtr hIcon);
'@

$Base = "http://127.0.0.1:$Port"
$PL   = [System.Globalization.CultureInfo]::GetCultureInfo('pl-PL')
$script:lastOk      = Get-Date
$script:lastSummary = [datetime]::MinValue
$script:today       = ''
$script:hIcon       = [IntPtr]::Zero
$script:lastKey     = ''

function Get-Json([string]$path) {
    $req = [System.Net.HttpWebRequest]::Create("$Base$path")
    $req.Timeout = 1500
    $req.ReadWriteTimeout = 1500
    $req.Proxy = $null
    $resp = $req.GetResponse()
    try {
        $sr = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
        return ($sr.ReadToEnd() | ConvertFrom-Json)
    } finally { $resp.Close() }
}

function Send-Shutdown {
    try {
        $req = [System.Net.HttpWebRequest]::Create("$Base/api/shutdown")
        $req.Method = 'POST'
        $req.ContentType = 'application/json'
        $req.Timeout = 3000
        $req.Proxy = $null
        $bytes = [System.Text.Encoding]::UTF8.GetBytes('{"stop_lhm": true}')
        $req.ContentLength = $bytes.Length
        $s = $req.GetRequestStream(); $s.Write($bytes, 0, $bytes.Length); $s.Close()
        $req.GetResponse().Close()
    } catch {}
}

function Test-LightTaskbar {
    try {
        $v = (Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize' -Name SystemUsesLightTheme -ErrorAction Stop).SystemUsesLightTheme
        return ($v -eq 1)
    } catch { return $false }
}

function Fmt($v, [string]$suffix, [int]$dec) {
    if ($null -eq $v) { return '-' }
    return ([double]$v).ToString("F$dec", $PL) + $suffix
}

function Set-TrayText([string]$text) {
    $light = Test-LightTaskbar
    $key = "$text|$light"
    if ($key -eq $script:lastKey) { return }          # rysuj tylko, gdy coś się zmieniło
    $script:lastKey = $key

    $size = [System.Windows.Forms.SystemInformation]::SmallIconSize
    $w = [Math]::Max($size.Width, 16); $h = [Math]::Max($size.Height, 16)
    $bmp = New-Object System.Drawing.Bitmap($w, $h, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    try {
        $g.Clear([System.Drawing.Color]::Transparent)
        $g.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
        $color = if ($light) { [System.Drawing.Color]::Black } else { [System.Drawing.Color]::White }
        $brush = New-Object System.Drawing.SolidBrush($color)
        $fmt = New-Object System.Drawing.StringFormat([System.Drawing.StringFormat]::GenericTypographic)
        $fmt.Alignment = [System.Drawing.StringAlignment]::Center
        $fmt.LineAlignment = [System.Drawing.StringAlignment]::Center
        $fmt.FormatFlags = [System.Drawing.StringFormatFlags]::NoWrap
        # dobierz rozmiar czcionki, żeby liczba zmieściła się na szerokość ikony
        $em = [single]($h * 0.82)
        while ($true) {
            $font = New-Object System.Drawing.Font('Segoe UI', $em, [System.Drawing.FontStyle]::Bold, [System.Drawing.GraphicsUnit]::Pixel)
            $sz = $g.MeasureString($text, $font, (New-Object System.Drawing.PointF(0, 0)), $fmt)
            if ($sz.Width -le ($w + 0.5) -or $em -le 6) { break }
            $font.Dispose()
            $em = [single]($em - 0.5)
        }
        $rect = New-Object System.Drawing.RectangleF(0, 0, $w, $h)
        $g.DrawString($text, $font, $brush, $rect, $fmt)
        $font.Dispose(); $brush.Dispose(); $fmt.Dispose()
    } finally { $g.Dispose() }

    $newH = $bmp.GetHicon()
    $bmp.Dispose()
    $notify.Icon = [System.Drawing.Icon]::FromHandle($newH)
    if ($script:hIcon -ne [IntPtr]::Zero) { [void][PCMon.Native]::DestroyIcon($script:hIcon) }
    $script:hIcon = $newH
}

function Set-Tip([string]$t) {
    if ($t.Length -gt 63) { $t = $t.Substring(0, 63) }   # limit NotifyIcon.Text w .NET Framework
    $notify.Text = $t
}

function Stop-Tray {
    $timer.Stop()
    $notify.Visible = $false
    $notify.Dispose()
    if ($script:hIcon -ne [IntPtr]::Zero) { [void][PCMon.Native]::DestroyIcon($script:hIcon); $script:hIcon = [IntPtr]::Zero }
    [System.Windows.Forms.Application]::Exit()
}

function Update-Tray {
    try {
        $now = Get-Json '/api/now'
        $script:lastOk = Get-Date
        $s = $now.latest
        if ($null -ne $s -and $null -ne $s.total_w) {
            Set-TrayText ([string][int][Math]::Round([double]$s.total_w))
        } else {
            Set-TrayText '-'
        }
        if (((Get-Date) - $script:lastSummary).TotalSeconds -ge 30) {
            $script:lastSummary = Get-Date
            try {
                $sum = Get-Json '/api/summary'
                $script:today = 'Dziś ' + (Fmt $sum.energy_kwh.today ' kWh' 2) + ' · ' + (Fmt $sum.cost.today (' ' + $sum.currency) 2)
            } catch {}
        }
        $mode = if ($s.measured) { '' } else { ' ≈' }
        $tip = "PC Monitor:$mode " + (Fmt $s.total_w ' W' 0) + "`n" +
               'CPU ' + (Fmt $s.cpu_t '°C' 0) + ' ' + (Fmt $s.cpu_l '%' 0) +
               ' · GPU ' + (Fmt $s.gpu_t '°C' 0) + ' ' + (Fmt $s.gpu_l '%' 0)
        if ($script:today) { $tip += "`n" + $script:today }
        Set-Tip $tip
    } catch {
        if (((Get-Date) - $script:lastOk).TotalSeconds -gt 15) {
            Stop-Tray                                       # serwer zatrzymany -> znikamy
        } else {
            Set-TrayText '-'
            Set-Tip 'PC Monitor: brak połączenia...'
        }
    }
}

# ---------------------------------------------------------------- ikona + menu
$notify = New-Object System.Windows.Forms.NotifyIcon
$menu = New-Object System.Windows.Forms.ContextMenuStrip

$miOpen = New-Object System.Windows.Forms.ToolStripMenuItem('Otwórz dashboard')
$miOpen.Font = New-Object System.Drawing.Font($miOpen.Font, [System.Drawing.FontStyle]::Bold)
$miOpen.add_Click({ Start-Process "$Base/" })
[void]$menu.Items.Add($miOpen)
[void]$menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))

$miStop = New-Object System.Windows.Forms.ToolStripMenuItem('Zatrzymaj PC Monitor')
$miStop.add_Click({
    $msg = "Zatrzymać PC Monitor?`n`nMonitorowanie i liczenie energii zostanie wyłączone (razem z LibreHardwareMonitor) " +
           "do następnego logowania albo do kliknięcia ikony PC Monitor."
    $r = [System.Windows.Forms.MessageBox]::Show($msg, 'PC Monitor',
            [System.Windows.Forms.MessageBoxButtons]::YesNo, [System.Windows.Forms.MessageBoxIcon]::Question)
    if ($r -eq [System.Windows.Forms.DialogResult]::Yes) {
        Send-Shutdown
        Stop-Tray
    }
})
[void]$menu.Items.Add($miStop)

$notify.ContextMenuStrip = $menu
$notify.add_MouseDoubleClick({ Start-Process "$Base/" })
Set-TrayText '…'
Set-Tip 'PC Monitor: uruchamianie...'
$notify.Visible = $true

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 2000
$timer.add_Tick({ Update-Tray })
$timer.Start()
Update-Tray

try {
    [System.Windows.Forms.Application]::Run()
} finally {
    if ($notify) { $notify.Dispose() }
    try { $mutex.ReleaseMutex() } catch {}
}

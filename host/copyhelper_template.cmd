@echo off
rem PocketDesk copy helper: sends every text copied on this computer to Recent copies on @@PC@@.
rem Double-click to set it up (again). It then runs by itself in the background after you sign in.
rem To remove it: Start menu, "Remove PocketDesk copy helper".
setlocal
set "PDH_MODE=%~1"
set "PDH_SELF=%~f0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$s=[IO.File]::ReadAllText($env:PDH_SELF); iex ($s.Substring($s.IndexOf('#PS'+'START')+8))"
exit /b
#PSSTART
$ErrorActionPreference = 'Stop'
$Url = '@@URL@@'
$Key = '@@KEY@@'
$Pin = '@@PIN@@'
$PcName = '@@PC@@'
$Mode = if ($args.Count) { $args[0] } else { $env:PDH_MODE }
$Dir = Join-Path $env:LOCALAPPDATA 'PocketDeskHelper'
$Ps1 = Join-Path $Dir 'helper.ps1'
$StopFile = Join-Path $Dir 'stop'
$LogFile = Join-Path $Dir 'helper.log'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$RunName = 'PocketDeskCopyHelper'
$Menu = Join-Path ([Environment]::GetFolderPath('Programs')) 'Remove PocketDesk copy helper.cmd'

Add-Type -TypeDefinition @'
using System;
using System.Net;
using System.Net.Security;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
public static class PdhClip {
    [DllImport("user32.dll")] public static extern uint GetClipboardSequenceNumber();
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern uint RegisterClipboardFormatW(string name);
    [DllImport("user32.dll")] static extern bool IsClipboardFormatAvailable(uint format);
    [DllImport("user32.dll")] static extern bool OpenClipboard(IntPtr owner);
    [DllImport("user32.dll")] static extern bool CloseClipboard();
    [DllImport("user32.dll")] static extern IntPtr GetClipboardData(uint format);
    [DllImport("kernel32.dll")] static extern IntPtr GlobalLock(IntPtr h);
    [DllImport("kernel32.dll")] static extern bool GlobalUnlock(IntPtr h);
    static bool Open() {
        for (int i = 0; i < 10; i++) { if (OpenClipboard(IntPtr.Zero)) return true; System.Threading.Thread.Sleep(20); }
        return false;
    }
    // Password managers and private windows mark what they copy as not for clipboard history or
    // monitors: leave those alone.
    public static bool Private() {
        foreach (string n in new string[] { "ExcludeClipboardContentFromMonitorProcessing", "Clipboard Viewer Ignore" })
            if (IsClipboardFormatAvailable(RegisterClipboardFormatW(n))) return true;
        uint f = RegisterClipboardFormatW("CanIncludeInClipboardHistory");
        if (!IsClipboardFormatAvailable(f)) return false;
        if (!Open()) return true;
        try {
            IntPtr h = GetClipboardData(f);
            if (h == IntPtr.Zero) return false;
            IntPtr p = GlobalLock(h);
            if (p == IntPtr.Zero) return false;
            try { return Marshal.ReadInt32(p) == 0; } finally { GlobalUnlock(h); }
        } finally { CloseClipboard(); }
    }
    public static string Text() {
        if (!IsClipboardFormatAvailable(13)) return null;     // CF_UNICODETEXT: not text (a picture, files)
        if (!Open()) return null;
        try {
            IntPtr h = GetClipboardData(13);
            if (h == IntPtr.Zero) return null;
            IntPtr p = GlobalLock(h);
            if (p == IntPtr.Zero) return null;
            try { return Marshal.PtrToStringUni(p); } finally { GlobalUnlock(h); }
        } finally { CloseClipboard(); }
    }
}
public static class PdhTls {
    static string pin;
    // trust the PC's own certificate (it may be self-made), and properly signed ones
    public static void Install(string p) {
        pin = p;
        ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
        if (!String.IsNullOrEmpty(p)) ServicePointManager.ServerCertificateValidationCallback = Check;
    }
    static bool Check(object s, X509Certificate c, X509Chain ch, SslPolicyErrors e) {
        if (e == SslPolicyErrors.None) return true;
        if (c == null) return false;
        using (SHA256 sha = SHA256.Create())
            return BitConverter.ToString(sha.ComputeHash(c.GetRawCertData())).Replace("-", "") == pin;
    }
}
'@

function Write-Log($msg) {
    try {
        if ((Test-Path -LiteralPath $LogFile) -and (Get-Item -LiteralPath $LogFile).Length -gt 200KB) {
            Move-Item -LiteralPath $LogFile -Destination ($LogFile + '.old') -Force
        }
        Add-Content -LiteralPath $LogFile -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $msg) -Encoding UTF8
    } catch {}
}

function Send-Body($obj) {
    $body = [Text.Encoding]::UTF8.GetBytes(($obj | ConvertTo-Json -Compress))
    Invoke-RestMethod -Uri ($Url + '/api/helper/clip') -Method Post -Headers @{ 'X-PocketDesk-Key' = $Key } `
        -ContentType 'application/json; charset=utf-8' -Body $body -TimeoutSec 8 -UseBasicParsing
}

function Stop-Running {
    if (-not (Test-Path -LiteralPath $Dir)) { return }
    New-Item -ItemType File -Force -Path $StopFile | Out-Null
    Start-Sleep -Milliseconds 1500
    Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
}

function Start-Watching {
    $created = $false
    $mutex = New-Object System.Threading.Mutex($true, 'Local\PocketDeskCopyHelper', [ref]$created)
    if (-not $created) { return }          # already running
    [PdhTls]::Install($Pin)
    Write-Log ('started: copies go to ' + $PcName + ' at ' + $Url)
    $seq = [PdhClip]::GetClipboardSequenceNumber()
    $last = $null
    $queue = New-Object System.Collections.ArrayList
    $nextTry = [DateTime]::MinValue
    while ($true) {
        if (Test-Path -LiteralPath $StopFile) { Write-Log 'stopped'; break }
        Start-Sleep -Milliseconds 400
        $n = [PdhClip]::GetClipboardSequenceNumber()
        if ($n -ne $seq) {
            $seq = $n
            Start-Sleep -Milliseconds 150          # let the copying app finish
            try {
                if (-not [PdhClip]::Private()) {
                    $t = [PdhClip]::Text()
                    if ($t -and $t.Trim() -and $t -ne $last -and $t.Length -le 20000) {
                        $last = $t
                        [void]$queue.Add(@{ text = $t; ts = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() })
                        while ($queue.Count -gt 50) { $queue.RemoveAt(0) }
                        $nextTry = [DateTime]::MinValue
                    }
                }
            } catch { Write-Log ('reading the clipboard failed: ' + $_.Exception.Message) }
        }
        # send in order; if the PC can't be reached, keep them (the last 50) and try again
        while ($queue.Count -and [DateTime]::Now -ge $nextTry) {
            try {
                $null = Send-Body $queue[0]
                $queue.RemoveAt(0)
            } catch {
                $m = $_.Exception.Message
                $wait = if ($m -match '401') { 300 } else { 10 }
                $nextTry = [DateTime]::Now.AddSeconds($wait)
                Write-Log ('could not reach ' + $PcName + ' (' + $queue.Count + ' waiting): ' + $m)
            }
        }
    }
    $mutex.ReleaseMutex()
}

function Install-Helper {
    Write-Host ''
    Write-Host ('  Setting up the PocketDesk copy helper, for ' + $PcName + '...')
    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    Stop-Running
    $src = [IO.File]::ReadAllText($env:PDH_SELF)
    $code = $src.Substring($src.IndexOf('#PS' + 'START') + 8)
    [IO.File]::WriteAllText($Ps1, $code, (New-Object System.Text.UTF8Encoding($true)))
    $run = 'powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $Ps1 + '" run'
    Set-ItemProperty -Path $RunKey -Name $RunName -Value $run
    $remove = "@echo off`r`npowershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$Ps1`" uninstall`r`n"
    [IO.File]::WriteAllText($Menu, $remove, (New-Object System.Text.ASCIIEncoding))
    Start-Process -FilePath 'powershell.exe' -WindowStyle Hidden `
        -ArgumentList @('-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $Ps1 + '"'), 'run')
    [PdhTls]::Install($Pin)
    Write-Host ''
    try {
        $null = Send-Body @{ ping = $true }
        Write-Host ('  Done. Connected to ' + $PcName + ' - OK.') -ForegroundColor Green
        Write-Host ('  Everything you copy on this computer now goes to Recent copies on ' + $PcName + ',')
        Write-Host '  even while the PocketDesk window is closed. It starts by itself when you sign in.'
    } catch {
        Write-Host ('  Set up, but ' + $PcName + ' could not be reached just now:') -ForegroundColor Yellow
        Write-Host ('  ' + $_.Exception.Message)
        Write-Host '  The helper keeps trying in the background (is the PC on, and Tailscale connected?).'
    }
    Write-Host ''
    Write-Host '  Copies that password managers mark as private are never sent.'
    Write-Host '  To remove it: Start menu, type "Remove PocketDesk copy helper".'
    Write-Host ''
    Read-Host '  Press Enter to close' | Out-Null
}

function Uninstall-Helper {
    Stop-Running
    Remove-ItemProperty -Path $RunKey -Name $RunName -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $Menu -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $Dir -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host ''
    Write-Host '  The PocketDesk copy helper is removed. Copies on this computer are no longer sent.'
    Write-Host ''
    Read-Host '  Press Enter to close' | Out-Null
}

switch ($Mode) {
    'run' { Start-Watching }
    'uninstall' { Uninstall-Helper }
    default { Install-Helper }
}

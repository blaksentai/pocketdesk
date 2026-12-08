# PocketDesk one-click installer for Windows.
# Run it with install-windows.bat (double-click). It will:
#   1. install the Python packages PocketDesk needs
#   2. ask you to choose your PocketDesk password (first run only)
#   3. make PocketDesk start automatically every time you sign in, and start it now
#   4. install Tailscale, sign you in, and give PocketDesk a private https:// address
#   5. show a QR code to open PocketDesk on your phone
#   6. optionally prepare this PC for Wake-on-LAN (remote power-on)
# Safe to run again: it skips steps that are already done.
param([string]$ForUser = "")

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$HostDir = Join-Path $Root "host"
$Port = 8765

function Say($msg, $color = "Cyan") { Write-Host ""; Write-Host "==> $msg" -ForegroundColor $color }
function Ok($msg) { Write-Host "    OK: $msg" -ForegroundColor Green }
function Warn($msg) { Write-Host "    ! $msg" -ForegroundColor Yellow }
function Fail($msg) { Write-Host ""; Write-Host "ERROR: $msg" -ForegroundColor Red; Read-Host "Press Enter to close"; exit 1 }
function Native([scriptblock]$cmd) {
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { & $cmd 2>&1 | ForEach-Object { "    $_" } } finally { $ErrorActionPreference = $old }
}
function WaitForAgent($seconds) {
    for ($i = 0; $i -lt $seconds; $i++) {
        try { Invoke-WebRequest "http://127.0.0.1:$Port/" -UseBasicParsing -TimeoutSec 2 | Out-Null; return $true } catch { Start-Sleep 1 }
    }
    return $false
}
function RemoveService {
    if (Get-Service -Name "PocketDesk" -ErrorAction SilentlyContinue) {
        Native { sc.exe stop PocketDesk } | Out-Null
        Start-Sleep 2
        Native { sc.exe delete PocketDesk } | Out-Null
    }
}
function AskYes($q, $default = $false) {
    $hint = if ($default) { "[Y/n]" } else { "[y/N]" }
    $a = Read-Host "$q $hint"
    if ([string]::IsNullOrWhiteSpace($a)) { return $default }
    return $a.Trim().ToLower().StartsWith("y")
}

# ---------------------------------------------------------------- elevate
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    # Remember who is installing, so the autostart task is created for this user (not the admin account)
    $me = "$env:USERDOMAIN\$env:USERNAME"
    Write-Host "PocketDesk needs administrator rights to set up autostart, Tailscale and Windows sign-in."
    Write-Host "Windows will ask for permission now..."
    try {
        Start-Process powershell.exe -Verb RunAs -ArgumentList @(
            "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"", "-ForUser", "`"$me`"")
    } catch { Fail "Administrator permission was refused." }
    exit 0
}
if (-not $ForUser) { $ForUser = "$env:USERDOMAIN\$env:USERNAME" }

Write-Host ""
Write-Host "  PocketDesk installer" -ForegroundColor White
Write-Host "  Setting up for: $ForUser"
Write-Host "  Folder: $Root"
Write-Host "  Tip: don't click inside this window while it works -- that pauses it. If it seems stuck, press Esc." -ForegroundColor DarkGray
if (-not (Test-Path (Join-Path $HostDir "server.py"))) { Fail "Can't find host\server.py. Run this from the PocketDesk folder." }

# ---------------------------------------------------------------- 1. Python + packages
Say "Step 1/6: Python packages"
$py = $null
foreach ($cand in @(@("py", "-3"), @("python"))) {
    try {
        $exe = & $cand[0] $cand[1..9] -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path $exe.Trim())) { $py = $exe.Trim(); break }
    } catch {}
}
if (-not $py) { Fail "Python wasn't found. Install it from https://python.org/downloads (tick 'Add python.exe to PATH') and run this again." }
$ver = & $py -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ([version]$ver -lt [version]"3.9") { Fail "Python $ver is too old; PocketDesk needs 3.9 or newer." }
Ok "Python $ver at $py"
$pyw = Join-Path (Split-Path $py) "pythonw.exe"
if (-not (Test-Path $pyw)) { $pyw = $py }

Native { & $py -m pip install --disable-pip-version-check --upgrade -r (Join-Path $HostDir "requirements.txt") qrcode }
if ($LASTEXITCODE -ne 0) {
    # one package failing stops pip installing any of them: try them one at a time
    Write-Host "    Retrying packages one at a time..."
    foreach ($line in Get-Content (Join-Path $HostDir "requirements.txt")) {
        $req = ($line -split "#")[0].Trim()
        if ($req) { Native { & $py -m pip install --disable-pip-version-check --upgrade $req } }
    }
    Native { & $py -m pip install --disable-pip-version-check qrcode }
}
if ($LASTEXITCODE -ne 0) { Fail "Installing Python packages failed (see the messages above)." }
Ok "packages installed"

# ---------------------------------------------------------------- 2. password
Say "Step 2/6: PocketDesk password"
$cfgPath = Join-Path $HostDir "config.json"
# Updating from a copy in another folder? Bring the old settings (password, saved Windows
# sign-in, relay) along instead of starting over.
if (-not (Test-Path $cfgPath)) {
    $old = @()
    $task = Get-ScheduledTask -TaskName "PocketDesk" -ErrorAction SilentlyContinue
    if ($task -and $task.Actions[0].WorkingDirectory) { $old += Join-Path $task.Actions[0].WorkingDirectory "config.json" }
    $svc = Get-CimInstance Win32_Service -Filter "Name='PocketDesk'" -ErrorAction SilentlyContinue
    $log = Get-ChildItem -Path (Split-Path $Root) -Filter "pocketdesk-service.log" -Recurse -Depth 3 -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($svc -and $log) { $old += Join-Path $log.DirectoryName "config.json" }
    foreach ($base in @((Split-Path $Root), (Split-Path (Split-Path $Root)), "$env:USERPROFILE\Documents",
                        "$env:USERPROFILE\Downloads", "$env:USERPROFILE\Desktop", "$env:USERPROFILE\OneDrive\Documents")) {
        if ($base -and (Test-Path $base)) {
            $old += Get-ChildItem -Path $base -Filter "config.json" -Recurse -Depth 4 -ErrorAction SilentlyContinue |
                Where-Object { $_.Directory.Name -eq "host" -and (Test-Path (Join-Path $_.DirectoryName "server.py")) } |
                ForEach-Object { $_.FullName }
        }
    }
    $found = $old | Where-Object { $_ -and (Test-Path $_) -and ((Resolve-Path $_).Path -ne $cfgPath) -and
                                   ((Get-Content $_ -Raw) -match '"password_hash"') } |
             Sort-Object { (Get-Item $_).LastWriteTime } -Descending | Select-Object -Unique -First 1
    if ($found) {
        Write-Host "    Found your settings from a previous install: $found"
        if (AskYes "    Use them (keeps your password, saved Windows sign-in and relay)?" $true) {
            Copy-Item $found $cfgPath
            $oldRelay = Join-Path (Split-Path (Split-Path $found)) "wake-relay\relay_config.json"
            $newRelay = Join-Path $Root "wake-relay\relay_config.json"
            if ((Test-Path $oldRelay) -and -not (Test-Path $newRelay)) { Copy-Item $oldRelay $newRelay }
            Ok "settings copied"
        }
    }
}
$hasPw = $false
if (Test-Path $cfgPath) { $hasPw = (Get-Content $cfgPath -Raw) -match '"password_hash"' }
if ($hasPw -and -not (AskYes "A password is already set. Change it?")) {
    Ok "keeping your existing password"
} else {
    Write-Host "    This is the password you'll type on your phone. Use 10+ characters."
    Write-Host "    (Nothing appears while you type -- that's normal.)"
    Push-Location $HostDir
    $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    & $py server.py --set-password
    $ErrorActionPreference = $old
    Pop-Location
    if ($LASTEXITCODE -ne 0) { Fail "Setting the password failed." }
}

# ---------------------------------------------------------------- 3. autostart
Say "Step 3/6: start PocketDesk automatically when you sign in"
$useService = $false
if (AskYes "Also let PocketDesk unlock the Windows lock screen from your phone? (installs the unlock service; still experimental)") {
    $useService = $true
}
# stop any copy that's already running so the new one can use the port
Get-ScheduledTask -TaskName "PocketDesk" -ErrorAction SilentlyContinue | Stop-ScheduledTask -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name like 'python%.exe'" |
    Where-Object { $_.CommandLine -like "*server.py*" -and $_.CommandLine -notlike "*--set-password*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

function InstallTask {
    RemoveService
    $action = New-ScheduledTaskAction -Execute $pyw -Argument "`"$HostDir\server.py`"" -WorkingDirectory $HostDir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $ForUser
    $principal = New-ScheduledTaskPrincipal -UserId $ForUser -LogonType Interactive -RunLevel Highest
    # no time limit (the Windows default stops tasks after 3 days), keep running on battery, restart if it crashes
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
    Register-ScheduledTask -TaskName "PocketDesk" -Action $action -Trigger $trigger -Principal $principal `
        -Settings $settings -Description "PocketDesk remote desktop agent" -Force | Out-Null
    Start-ScheduledTask -TaskName "PocketDesk"
    Ok "PocketDesk will start every time $ForUser signs in, and is starting now"
}

if ($useService) {
    Write-Host "    Installing pywin32 (Windows service support)..."
    Native { & $py -m pip install --disable-pip-version-check pywin32 }
    $post = Join-Path (Split-Path $py) "Scripts\pywin32_postinstall.py"
    if (Test-Path $post) {
        Write-Host "    Registering pywin32 with Windows..."
        Native { & $py $post -install -silent } | Out-Null
    }
    Unregister-ScheduledTask -TaskName "PocketDesk" -Confirm:$false -ErrorAction SilentlyContinue
    RemoveService
    Write-Host "    Installing the PocketDesk service..."
    Push-Location $HostDir
    Native { & $py winservice.py --startup auto install }
    Pop-Location
    Write-Host "    Starting it (up to 40 seconds)..."
    Native { sc.exe start PocketDesk } | Out-Null      # doesn't wait, so it can't hang
    if (WaitForAgent 40) {
        Ok "unlock service installed and running"
    } else {
        Warn "The unlock service didn't start, so PocketDesk will use normal autostart instead."
        Warn "(Lock-screen unlock won't be available; everything else works.)"
        $useService = $false
        InstallTask
    }
} else {
    InstallTask
}

if (WaitForAgent 20) { Ok "PocketDesk is running on port $Port" }
else { Warn "PocketDesk didn't answer yet. If the phone can't connect later, run 'python server.py' in the host folder to see why." }

# ---------------------------------------------------------------- 4. Tailscale
Say "Step 4/6: Tailscale (private access from anywhere)"
$ts = Join-Path $env:ProgramFiles "Tailscale\tailscale.exe"
if (-not (Test-Path $ts)) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Fail "winget isn't available. Install Tailscale from https://tailscale.com/download, then run this again."
    }
    Native { winget install --id Tailscale.Tailscale -e --silent --accept-source-agreements --accept-package-agreements }
    for ($i = 0; $i -lt 30 -and -not (Test-Path $ts); $i++) { Start-Sleep 1 }
    if (-not (Test-Path $ts)) { Fail "Tailscale didn't install. Install it from https://tailscale.com/download, then run this again." }
    Start-Sleep 5
}
Ok "Tailscale installed"

function TsStatus { try { (& $ts status --json 2>$null | Out-String) | ConvertFrom-Json } catch { $null } }
$st = TsStatus
if (-not $st -or $st.BackendState -ne "Running") {
    Write-Host "    Sign in to Tailscale in the browser window that opens (create a free account if you need one)."
    Write-Host "    Remember which account you use: you'll sign in to the same one on your phone."
    Native { & $ts up }
    $st = TsStatus
}
if (-not $st -or $st.BackendState -ne "Running") { Fail "Tailscale isn't signed in. Open Tailscale from the Start menu, sign in, then run this again." }
$dns = $st.Self.DNSName.TrimEnd(".")
Ok "signed in as this device: $dns"

Write-Host "    Giving PocketDesk a private https address..."
Write-Host "    (If Tailscale shows a link to 'enable HTTPS / Serve', open it, click Enable, and come back.)"
Native { & $ts serve --bg $Port }
if ($LASTEXITCODE -ne 0) { Fail "'tailscale serve' failed (see above)." }
$url = "https://$dns"
Ok "PocketDesk address: $url"

# Only reachable through Tailscale from now on (not open on the local network)
Native { & $py -c "import json,sys; p=sys.argv[1]; c=json.load(open(p)); c['bind']='127.0.0.1'; json.dump(c,open(p,'w'),indent=2)" $cfgPath }
if ($useService) { Native { sc.exe stop PocketDesk } | Out-Null; Start-Sleep 3; Native { sc.exe start PocketDesk } | Out-Null }
else { Stop-ScheduledTask -TaskName "PocketDesk"; Start-Sleep 2; Start-ScheduledTask -TaskName "PocketDesk" }
Ok "PocketDesk now only accepts connections through Tailscale"

# ---------------------------------------------------------------- 5. phone
Say "Step 5/6: your phone"
$qr = Join-Path $env:TEMP "pocketdesk-qr.png"
$old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
& $py -c "import qrcode,sys; q=qrcode.QRCode(border=2); q.add_data(sys.argv[1]); q.make(); q.print_ascii(invert=True); q.make_image().save(sys.argv[2])" $url $qr
$ErrorActionPreference = $old
if (Test-Path $qr) { Start-Process $qr }
Write-Host ""
Write-Host "    On your phone:" -ForegroundColor White
Write-Host "      1. Install the Tailscale app (App Store / Google Play) and sign in with the SAME account."
Write-Host "      2. Scan the QR code (or open $url)."
Write-Host "      3. iPhone: Safari > Share > Add to Home Screen.  Android: Chrome > menu > Install app."
Write-Host "      4. Open PocketDesk from your home screen and sign in."
Write-Host "      5. In the app: More > Windows sign-in, to save your Windows password (unlock + auto sign-in)."

# ---------------------------------------------------------------- 6. Wake-on-LAN
Say "Step 6/6: remote power-on (optional)"
if (AskYes "Prepare this PC for Wake-on-LAN (power on from your phone)?") {
    $nics = Get-NetAdapter -Physical | Where-Object { $_.MediaType -eq "802.3" -and $_.InterfaceDescription -notmatch "Virtual|Wi-?Fi|Wireless|Bluetooth" }
    if (-not $nics) { Warn "No wired Ethernet adapter found. Wake-on-LAN needs the PC plugged in with a network cable." }
    foreach ($n in $nics) {
        try { Set-NetAdapterPowerManagement -Name $n.Name -WakeOnMagicPacket Enabled -ErrorAction Stop } catch { Warn "couldn't set wake-on-magic-packet on $($n.Name)" }
        foreach ($prop in @("Wake on Magic Packet", "Wake on magic packet", "Shutdown Wake-On-Lan", "Wake on LAN")) {
            try { Set-NetAdapterAdvancedProperty -Name $n.Name -DisplayName $prop -DisplayValue "Enabled" -ErrorAction Stop } catch {}
        }
        Ok "Wake-on-LAN enabled on '$($n.Name)'  -- MAC address for the wake relay: $($n.MacAddress -replace '-', ':')"
    }
    # Fast Startup keeps the network card off at shutdown, which blocks Wake-on-LAN
    Set-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power" -Name HiberbootEnabled -Value 0 -Type DWord
    Ok "Fast Startup turned off"
    Warn "Also turn on 'Wake on LAN' / 'Power On By PCI-E' in your BIOS/UEFI settings (this can't be done from Windows)."
    Warn "Then set up the wake relay on an always-on device (see wake-relay\install-relay.sh and the README)."
}

Say "All done!" "Green"
Write-Host "    PocketDesk: $url"
Write-Host "    To uninstall later: run uninstall-windows.bat"
Read-Host "Press Enter to close"

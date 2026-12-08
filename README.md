# PocketDesk: control your computer from your phone

PocketDesk is a small remote desktop app you host yourself. A lightweight agent runs on your computer and streams the screen to a **mobile web app** that you install on your phone's home screen. It's built for touch: a trackpad mode, a tap-where-you-want mode, pinch-zoom, a keys bar and a one-app-at-a-time view. It can also **shut down, restart and sleep** your computer, and **power it back on** with Wake-on-LAN.

<p>
<img src="docs/viewer.png" width="180"> <img src="docs/keys-fill.png" width="180"> <img src="docs/power.png" width="180"> <img src="docs/offline.png" width="180">
</p>

```
 ┌──────────── your phone, anywhere ────────────┐
 │  PocketDesk web app (installable PWA)        │
 └──────┬──────────────────────────────┬────────┘
        │  encrypted tunnel             │  "Power on"
        │  (Tailscale / Cloudflare)     │
 ┌──────▼──────────────┐      ┌─────────▼──────────────────┐
 │ Your computer       │◄─────│ Wake relay (Raspberry Pi,  │
 │ host/server.py      │ WoL  │ NAS… always on, same LAN)  │
 │ screen + input +    │magic │ wake-relay/wake_relay.py   │
 │ power commands      │packet│                            │
 └─────────────────────┘      └────────────────────────────┘
```

## Features

| | |
|---|---|
| **Mobile-adapted view** | **Fit** shows the whole screen. **Fill** fills your phone's screen. **Zoom** magnifies and follows the pointer so text is readable. You can also pinch to zoom anywhere. **Apps** maximizes one window and crops the stream to it, so a desktop app fills your phone like a mobile app. |
| **Two input modes** | **Trackpad**: drag to move the pointer, tap to click. **Touch**: use the screen like your phone. Tap to click, swipe to scroll (flicks keep gliding), long-press then drag to select text or move things, and long-press to right-click. On Windows, taps are real touch input. |
| **Files and photos** | Send photos straight from your phone's **camera** or gallery, or any file, to the PC. Browse the PC's folders, save files to your phone, **share** them to WhatsApp, email and other apps, or open them on the PC. On Android, PocketDesk appears in the **Share** menu of every app. |
| **Media and sound** | Play/pause, next and previous for whatever's playing (Spotify, YouTube, Netflix…), a **volume** slider and mute. **Hear the PC's sound on your phone** on Windows and Linux, at about 1.5 MB per minute. **Video mode** streams at up to 60 fps for watching, with a short smoothing buffer (like streaming apps) so Wi-Fi hiccups don't show as stutter. |
| **Clipboard** | Copy text on the phone and paste it on the PC, or the other way round. Links shared to PocketDesk land on the PC's clipboard. |
| **Keyboard** | Your phone's keyboard (autocorrect and dictation work). A keys bar adds Esc, Tab, arrows, F1–F12 and sticky Ctrl/Alt/Shift/Win (tap once for one key, double-tap to lock). It also has shortcut buttons (Copy, Paste, Undo, App switch, Task Manager…) that adapt to Windows or macOS. |
| **Power** | Shut down, restart, sleep, hibernate, lock and sign out. **Power on** works through Wake-on-LAN. |
| **Smooth video streaming** | The screen is sent as **H.264 video**, encoded by the PC's graphics chip (NVIDIA, Intel or AMD) when it has one, and decoded by the phone's hardware. That's about 20x less data than pictures. Several frames travel at once, so a slow connection doesn't cap the frame rate, and the bitrate adapts within seconds so delay doesn't build up. An idle screen uses almost no data. Phones that can't decode H.264 get JPEG pictures instead (Settings › Streaming). |
| **Saved logins** | The phone remembers your PocketDesk login ("Stay signed in"), and works with iCloud Keychain, Google Password Manager and other password managers. Your **Windows/Mac/Linux sign-in password** can be saved encrypted on the computer, so PocketDesk can type it to unlock the computer, fill password prompts, and **sign in to Windows automatically** after a power-on. |
| **Multi-monitor** | You can switch screens from the Apps sheet. |
| **Security** | Password with scrypt hashing, signed session tokens that last 30 days, and a lockout after 5 failed logins. Nothing goes through a third-party server. |

Works on **Windows 10/11, macOS and Linux (X11)**.

---

## 1. Set up the host (your computer)

### Windows: one-click install

Double-click **`install-windows.bat`** and follow the prompts. It does steps 1 and 2 below for you:
- installs the Python packages
- has you choose your PocketDesk password
- makes PocketDesk start at every sign-in, and offers to install the unlock service instead
- installs Tailscale, signs you in and gives PocketDesk a private `https://` address
- shows a **QR code** to scan with your phone
- optionally gets the PC ready for Wake-on-LAN

You can run it again at any time; it skips whatever is already done. `uninstall-windows.bat` removes it all again.

For the wake relay on a Raspberry Pi or other Linux box, run `wake-relay/install-relay.sh`.

### Manual setup (any OS)

You need Python 3.9 or newer.

```bash
cd remote-desktop/host
pip install -r requirements.txt
python server.py --set-password       # choose a strong password (10+ characters)
python server.py
```

On startup it prints the address to open, and the **MAC address** you'll need for power-on.

Platform notes:

- **Windows**: run it as your normal signed-in user, not as a Windows service (services can't see the desktop). To start it automatically at sign-in, run `host\autostart\windows-install.bat`. It runs with highest privileges so it can also control apps that run as administrator.
- **macOS**: on the first run, allow **Screen Recording** and **Accessibility** for Terminal (or Python) in System Settings → Privacy & Security, then restart it. For autostart, see `host/autostart/com.pocketdesk.agent.plist`.
- **Linux**: needs an **X11** session. Wayland isn't supported, so choose "Ubuntu on Xorg" or similar at the login screen. Run `sudo apt install wmctrl` to enable the Apps view. For autostart, see `host/autostart/pocketdesk.desktop`.

## 2. Reach it when you're away from home

**Don't** forward the port on your router to plain HTTP. Use one of these:

### Option A: Tailscale (recommended, free, about 5 minutes)

1. Install [Tailscale](https://tailscale.com/download) on your computer **and** your phone, and sign in to the same account on both.
2. On the computer, run:
   ```bash
   tailscale serve --bg 8765
   ```
   This gives you a private HTTPS address such as `https://my-pc.your-tailnet.ts.net` that only your devices can open.
3. Open that address on your phone. Leave Tailscale switched on on the phone.

To make PocketDesk reachable *only* through Tailscale, run it with `python server.py --bind 127.0.0.1`.

### Option B: Cloudflare Tunnel

Run `cloudflared tunnel --url http://localhost:8765` (or set up a named tunnel), and put **Cloudflare Access** (email one-time-code login) in front of it so the page isn't open to the whole internet.

### Install it like an app

On the HTTPS address, use Safari → Share → **Add to Home Screen** (iPhone), or Chrome → ⋮ → **Install app** (Android). It then opens full screen. It also caches itself, so the **Power on** screen still opens when your computer is off.

## 3. Power on remotely (Wake-on-LAN)

A computer that's switched off can't run software, so turning it on needs a second, always-on device on the **same home network**. This can be a Raspberry Pi, a NAS, an old laptop, or any Linux/Mac/Windows box with Python 3.8+ (no extra packages needed).

**a) Enable Wake-on-LAN on your computer**

- **BIOS/UEFI**: turn on *Wake on LAN*, *Power On By PCI-E* or *Resume by LAN*. Turn off *ErP/EuP* or *Deep Sleep*.
- **Windows**: in Device Manager → your Ethernet adapter → Power Management, tick *Allow this device to wake the computer* and *Only allow a magic packet*. On the Advanced tab, enable *Wake on Magic Packet*. Turn off **Fast Startup** (Control Panel → Power Options → Choose what the power buttons do).
- **Linux**: `sudo ethtool -s eth0 wol g` (make it persistent with NetworkManager: `nmcli c modify "<conn>" 802-3-ethernet.wake-on-lan magic`).
- **macOS**: System Settings → Energy → *Wake for network access*. Waking from full shutdown isn't supported on Macs, only waking from sleep.
- Use **wired Ethernet**. Wake from shutdown over Wi-Fi rarely works.

**b) Run the relay on the always-on device**

```bash
cd remote-desktop/wake-relay
python3 wake_relay.py --setup    # MAC address, computer's LAN IP, relay password
python3 wake_relay.py            # listens on port 8766
```

Use the **wired adapter's** MAC address. PocketDesk prints its best guess at startup, but if your computer has several network adapters, check with `ipconfig /all` (Windows), `ip link` (Linux) or `ifconfig` (macOS).

Run it permanently with the included systemd unit (`pocketdesk-relay.service`). Make it reachable the same way as the host: install Tailscale on the Pi and run `tailscale serve --bg --https=443 8766`.

**c) Link the relay in the app:** go to **More → Wake-on-LAN relay**, enter the relay's address (for example `https://raspberrypi.your-tailnet.ts.net`), tap **Link relay** and enter the relay password. From then on, **Power → Power on** wakes the computer. If the computer is offline when you open the app, you get a big **Power on** button. The relay's address also works on its own as a simple "Power on" page.

> If the app uses `https://`, the relay must also use `https://`, because browsers block mixed content. Tailscale serve handles both.

**After a cold boot**, PocketDesk only starts once someone signs in. On Windows, turn on **More → Windows sign-in → Sign in automatically** (see section 4). On macOS use Users & Groups → Automatic login, and on Linux your display manager's auto-login setting.

## 4. Saved logins and Windows sign-in

**PocketDesk login (on your phone).** Leave **Stay signed in on this phone** ticked and you stay signed in for 30 days. Your phone's password manager also offers to save the password. On Android/Chrome, PocketDesk then signs you back in by itself when the 30 days run out. Untick it on a shared phone, and you're signed out when you close the app.

**Computer sign-in (saved on your computer).** Under **More → Windows sign-in** (or "Mac/Computer sign-in"), enter your account username and password, plus your PocketDesk password to confirm. Then:

- **🔑 Password** in the Keys bar types it into whatever has focus. Use it for password prompts, `sudo`, website logins and similar.
- **Power → Unlock** (or the **Unlock** bar that appears when PocketDesk sees the lock screen) wakes the lock screen and signs in.
- **Sign in to Windows automatically after a restart or power-on**: after a remote **Power on** or **Restart**, Windows signs straight in, PocketDesk starts, and you're back in. This works like Microsoft's Autologon tool: the password is kept in Windows' protected LSA storage, never as plain text in the registry. It needs PocketDesk to run as administrator (`windows-install.bat` and the unlock service both do), and your **real account password, not your PIN**. It also turns off "Only allow Windows Hello sign-in", because Windows needs that off for automatic sign-in.

How it's protected: the password is encrypted on the computer with a key held by Windows DPAPI, the macOS Keychain or the Linux keyring (`secret-tool`). Saving or changing it, or turning on automatic sign-in, requires your PocketDesk password again, not just a signed-in phone. The phone can ask PocketDesk to *type* the password, but it can never read it back. On Linux without a keyring, the key is kept in `config.json` (file mode 600), which hides the password but doesn't truly protect it. The Settings screen tells you which protection is in use.

### Unlocking Windows from your phone (unlock service)

Windows keeps the lock screen, the sign-in screen and admin (UAC) prompts on a protected "secure desktop" that ordinary apps can't see. To control them, install PocketDesk as a service. It runs as SYSTEM and starts PocketDesk inside your session, which is the same approach VNC and RustDesk use. In an **Administrator** terminal, in the `host` folder:

```bat
pip install pywin32
schtasks /delete /tn PocketDesk /f
REM (the line above removes the normal autostart task, if you installed it)
python winservice.py --startup auto install
python winservice.py start
```

Once it's running you can see and unlock the lock screen, approve UAC prompts, and use a **Ctrl+Alt+Del** button in the Keys bar. To remove it: `python winservice.py stop` and then `python winservice.py remove`. The service writes a log to `host\pocketdesk-service.log`.

> I tested this feature on Linux. The Windows-only parts (DPAPI, automatic sign-in, the unlock service and Ctrl+Alt+Del) were written against Windows' documented APIs but haven't been run on a real Windows PC yet. If something misbehaves, check `pocketdesk-service.log` and the Windows Event Viewer (Application log, source "PocketDesk").

## Gestures

| | Trackpad mode | Touch mode |
|---|---|---|
| Tap | Left-click at the pointer | Left-click where you tap |
| Two-finger tap | Right-click | Right-click where you tap |
| Three-finger tap | Middle-click | Middle-click |
| One-finger drag | Move the pointer | Swipe to scroll (flick to keep gliding); pans the view when zoomed in |
| Long-press, then drag | Click-and-drag (select text, move windows) | Click-and-drag from that spot (select text, move things) |
| Long-press, then let go | | Right-click (Copy, Paste and other menus) |
| Two-finger drag | Scroll | Scroll |
| Pinch | Zoom the view | Zoom the view |

In Touch mode, two-finger drag pans the view when you're zoomed in, and scrolls the PC when you're not. On Windows, PocketDesk sends genuine touch input, so apps react exactly as they would on a touchscreen.

The **Fit / Fill / Zoom** button cycles through view presets. **Type** opens your phone's keyboard, and **Keys** opens the special keys bar.

## Security notes

- Your computer's sign-in password is stored encrypted and can't be read from the phone (section 4).
- Passwords are stored only as scrypt hashes, in `host/config.json` and `wake-relay/relay_config.json` (file mode 600). Running `--set-password` again signs out every phone.
- Always use an encrypted tunnel (Tailscale or Cloudflare) or `--cert/--key` for TLS. Plain `http://` should only be used on your own home Wi-Fi.
- The agent can control your whole computer, so use a unique, long password.

## Known limitations

- **Windows lock screen and UAC prompts** need the unlock service (section 4). Without it, a locked PC has to be unlocked in person, and PocketDesk warns you before locking. The **macOS lock screen** can't be controlled by apps at all. Linux/X11 screen lockers work.
- Sound streaming isn't available on macOS, because macOS can't capture its own sound without extra software. It's mono, about phone-call-to-radio quality, so it suits videos and speech rather than hi-fi music.
- Sharing from other apps needs Android (Chrome). iPhones can still send files with **Files → Send files**.
- Linux needs X11. Wayland isn't supported.

## Project layout

```
host/                 runs on the computer you want to control
  server.py           web server, WebSocket stream, API
  capture.py          screen capture + JPEG encoding (mss + Pillow)
  control.py          mouse/keyboard injection (pynput/XTest) + power commands
  windows.py          window list / focus / bounds for the Apps view
  files.py            file transfer (send, browse, download, open on PC)
  media.py            volume, media keys, clipboard, sound streaming
  auth.py             password hashing, tokens, login rate limiting
  vault.py            encrypted storage for the computer's sign-in password
  winsignin.py        Windows automatic sign-in, secure-desktop access, Ctrl+Alt+Del
  winservice.py       optional Windows service for lock-screen/UAC access
  static/             the mobile web app (PWA)
  autostart/          start-at-login helpers for Windows, macOS, Linux
wake-relay/
  wake_relay.py       Wake-on-LAN relay + status (stdlib only)
  pocketdesk-relay.service
```

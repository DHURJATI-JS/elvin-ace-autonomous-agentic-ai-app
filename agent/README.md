# Elvin Ace device agent

A small Python program that lets the Elvin Ace app control this computer from any signed-in device on your home
network: open a YouTube song, launch apps and bring their window to the front, take screenshots, click buttons it
finds on screen (OCR), type text - only into the window it was meant for -, show notifications, read the network configuration (ipconfig), lock / sleep / restart / shut down (with your
approval), or run Claude Code in a project folder (with your approval). Up to 10 devices (Windows, macOS, Linux) can
be paired.

> **Remote control is powerful.** Anyone who can sign in to Elvin Ace can run the allowed actions on paired
> devices. Only pair computers you own, keep the app on your home network, and keep power / Claude Code disabled
> in the local policy unless you need them. Unpair a device (Devices page → Remove) to revoke its token at once.

## 0. This PC (nothing to install)

The PC that runs Elvin Ace can be controlled without installing anything: **Devices → This PC → Pair this PC**, or
ask in the chat ("open ipconfig on this device") and approve the card *Pair this PC so Elvin can control it*. Elvin
never pairs it without that approval. The server then runs this same agent from its own `.venv`, without a console
window, with its files in the app's data folder:

```
.venv\Scripts\python.exe -I -u -X utf8 agent\elvin_agent.py --server http://127.0.0.1:8777 --pair <code>
    --name "<hostname> (this PC)" --config data\local-agent\config.json --policy data\local-agent\policy.json
    --parent-pid <server pid>
```

It starts with the server from then on and stops with it (`--parent-pid`: it also exits by itself when the server
process is gone). Stop / Start / Unpair it on the Devices page. Its `data\local-agent\policy.json` works exactly like
below (power, Claude Code and stopping processes off). In the chat, "this device", "my pc", "this computer", "here"
or "localhost" mean the device you are chatting from: this PC when the browser runs on it, else the paired agent at
your browser's address (agents report their own addresses for that).

## 1. Pair (all systems)

1. In Elvin Ace open **Devices → Add device**, give the device a name and copy the command for its OS. The
   one-time code is valid for 10 minutes and can be used once.
2. Run the command on the device. It downloads `elvin_agent.py` + `requirements.txt` from the app (the download
   link only works with a valid pairing code), creates a virtual environment, installs the packages and pairs:

   ```
   python elvin_agent.py --server http://<server-LAN-IP>:8777 --pair ABCD-EFGH --name "Gaming PC"
   ```

3. The agent stays connected and shows up **online** on the Devices page. Later runs need no arguments:
   `python elvin_agent.py`. Stop it with Ctrl+C.

The device token is stored only on this computer, readable by your user only:

| OS | config + policy folder |
|---|---|
| Windows | `%APPDATA%\ElvinAgent\` (`config.json`, `policy.json`; ACL restricted to your user) |
| macOS | `~/Library/Application Support/ElvinAgent/` (mode 600) |
| Linux | `~/.config/elvin-agent/` (mode 600) |

The app stores only the SHA-256 hash of the token. `python elvin_agent.py --unpair` forgets it locally.

## 2. Per-OS setup

### Windows 10 / 11
* Install Python 3.9+ from python.org (tick *Add python.exe to PATH*) or `winget install Python.Python.3.12`.
* PowerShell (the pairing dialog's Windows command does all of this):
  ```powershell
  mkdir $HOME\elvin-agent -Force; cd $HOME\elvin-agent
  # download elvin_agent.py and requirements.txt (links are in the pairing dialog)
  py -m venv .venv; .\.venv\Scripts\python -m pip install -r requirements.txt
  .\.venv\Scripts\python elvin_agent.py --server http://<server-LAN-IP>:8777 --pair ABCD-EFGH --name "Gaming PC"
  ```
* Start automatically at sign-in (optional):
  ```powershell
  schtasks /create /tn "Elvin Agent" /sc onlogon /rl limited /tr "\"$HOME\elvin-agent\.venv\Scripts\pythonw.exe\" \"$HOME\elvin-agent\elvin_agent.py\""
  ```
* Shutdown / restart use `shutdown /s|/r /t 30` - Windows shows its own countdown; `shutdown /a` (or *Cancel* in
  the app) aborts. Sleep may hibernate when hibernation is enabled.

### macOS 12+
* `python3` from python.org or Homebrew (`brew install python`).
  ```bash
  mkdir -p ~/elvin-agent && cd ~/elvin-agent
  python3 -m venv .venv && ./.venv/bin/python -m pip install -r requirements.txt
  ./.venv/bin/python elvin_agent.py --server http://<server-LAN-IP>:8777 --pair ABCD-EFGH --name "MacBook"
  ```
* **Permissions:** System Settings → Privacy & Security → *Screen Recording* (screenshots, OCR) and
  *Accessibility* (mouse / keyboard) for the app you run the agent from (Terminal, iTerm, or the python binary).
* Autostart: a LaunchAgent `~/Library/LaunchAgents/ace.elvin.agent.plist` running
  `~/elvin-agent/.venv/bin/python ~/elvin-agent/elvin_agent.py` with `RunAtLoad` and `KeepAlive`.

### Linux (X11 desktop)
* ```bash
  sudo apt install python3-venv python3-tk python3-dev xdotool libnotify-bin xclip   # Debian/Ubuntu
  mkdir -p ~/elvin-agent && cd ~/elvin-agent
  python3 -m venv .venv && ./.venv/bin/python -m pip install -r requirements.txt
  ./.venv/bin/python elvin_agent.py --server http://<server-LAN-IP>:8777 --pair ABCD-EFGH --name "Linux box"
  ```
* Screenshots and mouse/keyboard need an **X11** session (or XWayland apps); pure Wayland sessions block them.
  `xdotool` lets the agent see the focused window (used to refuse typing into terminals).
* Power uses `systemctl poweroff|reboot|suspend` and `loginctl lock-session` (polkit may ask for rights).
* Autostart: a systemd user service (`~/.config/systemd/user/elvin-agent.service`, `ExecStart=` the venv python +
  `elvin_agent.py`, then `systemctl --user enable --now elvin-agent`).

## 3. Local policy (`policy.json`)

Created with safe defaults on the first run. The app can never change it - it is the device owner's final say.

| key | default | meaning |
|---|---|---|
| `allow_commands` | the harmless ones | commands this device accepts (`network_info` since policy version 2, `focus_window` + `list_windows` since version 3, `find_element` + `click_element` + `set_text` since version 4, `run_console` since version 5, `open_document` since version 6) |
| `deny_commands` | `[]` | always refused |
| `power.enabled` | **false** | shutdown/restart/sleep/lock (`--allow-power` turns it on). The app also needs your approval + password |
| `power.cancel_window_s` | 30 | countdown before shutdown/restart/sleep; cancel from the app (or `shutdown /a` on Windows) |
| `claude_code.enabled` | **false** | `--allow-claude-code C:\code\site` turns it on for that folder (repeatable) |
| `claude_code.allowed_folders` | `[]` | Claude Code only runs inside these folders (symlinks resolved) |
| `claude_code.permission_mode` | `dontAsk` | with `allowed_tools` = Read/Edit/Write/Glob/Grep: no shell. `bypassPermissions` is refused |
| `kill_process.enabled` | **false** | stopping processes (system processes are always protected) |
| `apps.deny` | shells, terminals, regedit, diskpart | apps that are never launched |
| `typing.allow_terminals` | **false** | typing into terminals / Run boxes is refused |
| `console.enabled` | true | `run_console`: one allow-listed console command (see below); Windows only |
| `console.allowed` | all allow-listed programs | narrow it, e.g. `["ipconfig", "ping"]` (sfc, dism, chkdsk need admin) |
| `console.allow_elevated` | true | runs as administrator (sfc, DISM, chkdsk) through the normal UAC prompt |
| `console.max_timeout_s` / `max_output_kb` | 2700 / 256 | the longest run and the most output sent back |
| `documents.enabled` | true | `open_document`: opens an existing document by its name |
| `documents.folders` | `[]` | extra folders it looks in, besides Documents, Desktop and Downloads |

`python elvin_agent.py --print-policy` shows the effective policy. See `policy.example.json`. A `policy.json`
written by agent 1.0 (version 1) that still allows every default command also allows `network_info` (read-only), and
one written by agent 1.1 (version 2) that still allows every default also allows `focus_window` and `list_windows`,
and one written by agent 1.2 (version 3) also `find_element`, `click_element` and `set_text`, and one written by agent
1.3 (version 4) also `run_console`, and one written by agent 1.4 (version 5) also `open_document` - in memory only, the file is not rewritten; a list you narrowed down (or an action you denied) stays exactly as it is.

### The right window (agent 1.2)

* `focus_window` brings an app's window to the front (`app`: "VS Code", "Notepad" ... or `title`: a window title;
  `wait_s` waits for an app that is still starting). Windows only lets the foreground program change the focus, so
  the agent attaches its input to the foreground and target windows (`AttachThreadInput`), then taps Alt twice (it
  counts as input and leaves no menu open), then `SwitchToThisWindow` - checking the result each time. macOS uses
  System Events (Accessibility permission), Linux `wmctrl` or `xdotool` (X11).
* `type_text`, `hotkey`, `click_text`, `click_xy` and `ocr_screen` take `expect_window`: when another window has the
  focus, the command is refused and names that window - nothing is typed, pressed or clicked into the wrong app. Known
  apps are recognised by their process (a browser tab titled "Visual Studio Code" is still the browser), others by the
  app part of the window title. When the focus moves while typing, Enter is not pressed.
* `click_text` and `ocr_screen` take a `region` of that window (`bottom-right`, `bottom`, `top-left` ... or a box
  `[x0, y0, x1, y1]` of fractions): only that part is read, so the click lands inside the window. `ocr_screen` with
  `find` is a read-only "locate" (texts with their screen position; `wait_s` reads again until they appear).
* `list_windows` (read-only): the open app windows, topmost first.
* The agent reports these abilities to the app (`info.features`); the app never sends `expect_window` to an older
  agent, which would ignore it - update every device's agent to use them.

### Finding buttons and inputs (agent 1.3)

`find_element` (read-only), `click_element` and `set_text` look for a button or an input box by its name,
placeholder, automation id or visible text instead of a fixed position: Windows UI Automation first (optional
`uiautomation` package - Electron apps such as VS Code expose their web content through it; Claude Code's input
there is an Edit named "Message input"), then OCR (read in overlapping pieces, thin strips padded, small crops again
at 2x/1.5x - a wide strip with small grey placeholder text used to read as "no text"), then the whole window when a
`region` missed (marked `fallback: "window"`). Chromium and Electron windows build their element tree only when asked,
so a nearly empty first look is repeated for up to 2.5 s (1.5, once per window). `click_element` prefers Invoke (buttons) and SetFocus (inputs) to a
mouse click; `set_text` types only after the cursor is confirmed in that field (Ctrl+A is never pressed elsewhere)
and reads the value back (`verified`). Both keep `expect_window` and the AI rules of `click_text` / `type_text`.

### Looking at a window and clicking a point (agent 1.5)

* `screenshot` takes `expect_window` (must have the focus) or `window` (any open window) and `region`, and returns
  `area`: the exact screen rectangle the picture shows, in the coordinates the mouse uses (physical pixels with any
  Windows DPI scaling, points on a Retina Mac). Picture pixel (px, py) is screen point
  `area.left + px * area.width / width` (same for y). The app draws a grid over that picture, finds what you described
  (an icon without a name) with its vision model and sends the point back.
* `click_xy` with `expect_window` clicks only inside that window, refuses a point that another window covers (a
  notification, an always-on-top tool; Windows), accepts points on monitors left of or above the first one, and with
  `glide` moves the cursor there visibly first. A click at a point the AI chose always needs the user's approval.
* `open_document` opens one existing document, found by its name (never a path), in its default app. It looks in
  Documents, Desktop and Downloads (where Windows really keeps them) and in `documents.folders`; only passive types
  (Word, Excel, PowerPoint, OpenDocument, PDF, text, CSV, EPUB, pictures) - never programs, scripts, shortcuts, web
  pages or files with macros. Links that lead out of those folders are skipped.

### Network info (`network_info`)

Read-only: the agent runs one fixed command per OS and nothing from the app reaches its arguments - Windows
`%SystemRoot%\System32\ipconfig.exe /all` (decoded with the console code page), Linux `ip addr` + `ip route` (+ the
`nameserver` lines of `/etc/resolv.conf`), macOS `/sbin/ifconfig` + `/usr/sbin/netstat -rn`. The app gets the text
(capped at 16 000 characters, lines naming a password / key / token redacted), the adapters (IPv4/IPv6, gateway,
DNS, MAC) and a one-line digest. "Open ipconfig" in the chat shows this output; a visible console window
(`launch_app` cmd with `/k ipconfig`) needs your approval **and** `cmd` removed from `apps.deny`.

### Console commands (`run_console`, agent 1.4)

One allow-listed command with exact arguments, its output and exit code back to the app (and the chat) - never
through a shell, never free text (`&`, `|`, `>`, quotes, `%`, paths ... are refused):

| program | allowed arguments | admin (UAC) + approval |
|---|---|---|
| `ipconfig` | none, `/all` | no |
| `ping` | `[-n 1-20] [-4/-6] <host>` | no |
| `tracert` | `[-d] [-h 1-30] [-4/-6] <host>` | no |
| `nslookup` | `<host> [<dns server>]` | no |
| `systeminfo`, `getmac [/v]`, `whoami [/user/groups]`, `netstat [-ano/-an/-r/-e]` | as shown | no |
| `sfc` | `/scannow`, `/verifyonly` | **yes** |
| `chkdsk` | `[C:] /scan` (online scan only) | **yes** |
| `DISM` | `/Online /Cleanup-Image /CheckHealth`, `/ScanHealth`, `/RestoreHealth` | **yes** |

The program always comes from `%SystemRoot%\System32`. sfc, DISM and chkdsk (and any run marked `elevated`) need the
app's approval first - also when scheduled ("run sfc /scannow in 5 minutes": approved when you schedule it) - and then
Windows shows its normal UAC prompt on this PC: someone has to click **Yes** there, the agent never bypasses or
answers it. The elevated run is `powershell Start-Process -Verb RunAs` of `cmd /d /s /c ""<exe>" <args> > "<temp
file>" 2>&1"`, built only from the validated parts; the agent reads the temp file back (sfc writes UTF-16) and
deletes it. A declined prompt is reported as "nothing ran".

### Android phones (`android_*`, agent 1.6)

A phone or tablet with Android is controlled **through** a computer that runs this agent, with Google's adb:

1. Put **platform-tools** on that computer (Android SDK Platform Tools from developer.android.com): adb on PATH, a
   `platform-tools` folder next to `elvin_agent.py`, or its full path in `policy.json` → `"android": {"adb": "..."}`.
2. On the phone: Settings → About phone → tap **Build number** 7 times; then Developer options → **USB debugging**.
   Plug it in and tap **Allow** (tick "Always allow from this computer").
   Without a cable (Android 11+): Developer options → **Wireless debugging** → *Pair device with pairing code*, and
   enter the address and code on the Devices page (`android_pair`, then `android_connect` with the address shown on
   the Wireless debugging screen). Only addresses on your own network are accepted.
3. The heartbeat lists the connected phones; the Devices page shows them under this computer.

What it can do: open a web page (`android_open_url`), open an app by name (`android_launch_app`: YouTube, Chrome,
WhatsApp... or any installed app whose package name fits), take a screenshot, read the model, Android version, battery
and screen size, and tap, swipe, type and press keys. Everything for the phone goes through `adb -s <serial> shell`
with each argument quoted for the phone's own shell - nothing from a chat runs as a command there. The AI needs your
approval for taps, swipes, typing and keys other than Home, Back, Recents and the volume / media keys, and pairing is
always yours. `"android": {"enabled": false}` switches it all off; `"input": false` keeps only opening, looking and
reading. A policy of version 6 that still allows every default gets the `android_*` actions on its own.

## 4. What the agent will never do

* delete files (there is no such command);
* type, press keys or click into another window than the one the app expected (`expect_window`) - it refuses and says
  which window has the focus, or which one covers the point;
* open programs, scripts, shortcuts or macro files as "documents" (`open_document` takes passive file types only);
* run arbitrary shell commands - apps start through the OS launcher (`os.startfile`, `open -a`, desktop entries),
  never through a shell; typed text that looks like a destructive shell command is refused; key combinations that
  open command runners (Win+R, Win+X, Alt+F2, Ctrl+Alt+T) are refused; command-line arguments for an app (e.g. a
  console `cmd /k ipconfig`) need the app's approval, are refused when they look destructive, and command runners
  stay in `apps.deny` unless you remove them;
* power off, run Claude Code or stop processes without the app's approval **and** the local policy;
* accept a server outside your home network over plain http (`--allow-public-server` overrides; not recommended).

Mouse / keyboard actions use pyautogui's fail-safe: slam the mouse into a screen corner to abort.

## 5. Claude Code from another device

With `--allow-claude-code <folder>` and the Claude Code CLI installed and signed in on this computer, the app can
run `claude -p` here. The instruction travels on stdin (never as a shell argument), the command uses
`--output-format stream-json --verbose --permission-mode <mode> --max-turns <n> --allowedTools <list>`, runs in the
allowed folder with a timeout, and every step streams back to the app's terminal. Each run needs your approval.

## 6. Troubleshooting

* *Connection refused: LAN only* - the app only accepts agents from your home network (`DEVICES_LAN_ONLY`).
* *invalid token* - the device was removed or never paired: pair again with a new code.
* *device blocked* - unblock it on the Devices page; the agent retries every 5 minutes.
* Cannot reach the server - same Wi-Fi? On the PC running Elvin Ace allow inbound TCP 8777 on *private* networks:
  `New-NetFirewallRule -DisplayName "Elvin Ace" -Direction Inbound -Protocol TCP -LocalPort 8777 -Profile Private -Action Allow`.
* `-v` prints debug logs; the last 300 agent log lines are also available to the app (`system_logs` source `agent`).
* *This PC* does not come online - see `data\local-agent\agent.log` (the Devices page shows the last error); the
  app must listen on loopback or `LOCAL_AGENT_SERVER_URL` must point at it (https needs a certificate this PC
  trusts).

# Device controller

> Controls the computers you paired with Elvin Ace, and Android phones connected to them: apps, websites, documents,
> clicks, typing, Claude Code and power.

## What it does

- Starts apps and brings their window to the front, opens websites in the default browser and plays music on YouTube.
- Opens a document by name: one of this app's documents, else a file in Documents, Desktop or Downloads. It can also
  write a new one in this app's Office, or type it into a new Word page after your approval (you save it yourself).
- Clicks things by their name, or by the text it reads on the screen. An icon without a name it finds by looking at a
  screenshot of the window with a grid over it; afterwards a picture shows where it clicked. If it cannot find
  something, you can name the grid cell (“it is in D3”), or type the steps once: it remembers them.
- Types text, only into the window it was meant for: if another app has the focus, nothing is typed and you are told.
- Opens Claude Code in VS Code, or sends it a message with a tested procedure: it types only your message, checks it
  and presses Enter after you approve.
- Gives Claude Code an instruction to run in a project folder on a device.
- Shows the network configuration (`ipconfig`) without changing anything, takes screenshots and shows system
  information.
- Shuts down, restarts, locks or puts a device to sleep, and blocks a device from using the app.
- **Android phones and tablets** connected to a paired computer (USB debugging, or wireless debugging on Android 11+,
  through Google's adb): opens web pages and apps on them, takes screenshots, reads the battery and Android version,
  and - after your approval - taps, swipes, types and presses keys. Home, Back and the volume keys need no approval.

It says directly what it cannot do: play games or react in real time, get past logins, CAPTCHAs or paywalls, control
iPhones, iPads, TVs, consoles or smart-home devices, or delete files and format drives on a computer. An Android phone
that is not connected yet gets the steps to connect it.

“This device”, “my pc” and “here” mean the device you are chatting from. If that is the PC Elvin Ace runs on and it is
not paired yet, Elvin offers to pair it first. Browser tabs are not devices; “my phone” is an Android phone connected to
one of your computers.

## When the AI uses it

When you ask it to do something on one of your computers.

- “Open Spotify on my laptop”
- “Open ipconfig on this device”
- “Say hi to Claude Code in VS Code on this PC”
- “Shut down the gaming PC”
- “Open YouTube on my phone” (an Android phone connected to a paired computer)

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `task` | text: list, launch, open_url, play_youtube, click_text, type, claude_code, recipe, focus, power or block | yes | What to do |
| `device` | text, up to 120 characters | no | Name or number of the device; the one you chat from when missing |
| `app` | text, up to 200 characters | no | The app to open |
| `url` | text, up to 2,000 characters | no | The link to open |
| `text` | text, up to 2,000 characters | no | The text to click, type or search for |
| `recipe` | text, up to 64 characters | no | Name of a tested procedure, for example `vscode-claude-code-send` |
| `folder` | text, up to 400 characters | no | The project folder for Claude Code |
| `instruction` | text, up to 4,000 characters | no | What Claude Code should do |
| `power_action` | text: shutdown, restart, sleep or lock | no | The power action |
| `device_id` | whole number | no | The device to block |

**You get:** what happened on the device, step by step, with a screenshot when one was taken; or an approval dialog when
the step needs one.

## What needs approval

- `device.claude_code`: every instruction to Claude Code; the dialog shows the exact text.
- `device.power`: every shutdown, restart, sleep or lock. This one also needs your password.
- `device.block`: blocking a device from using the app.

It also asks before it clicks by position (found on a screenshot), operates an app step by step, presses Enter, clicks
a button such as Delete, Send, Buy, OK or Install, opens an app outside the
everyday apps or with command-line arguments, or runs a tested procedure that sends something. Pairing this PC for the
first time asks too. Nothing happens on a device before you answer.

In this copy these steps ask every time: `device.run_recipe`, `device.operate`, `device.click_on`.

## Limits and safety

- Only devices you paired can be controlled (at most 10, `LIMIT_DEVICES_TOTAL`), and only commands from a fixed list
  run. The device's own settings decide last.
- At most 20 device commands per minute (`LIMIT_DEVICE_COMMANDS_PER_MINUTE`).
- Needs the Elvin device agent on each computer (the devices feature). Clicking and typing need screen access there.
- Run limits: at most 12 steps, 600 seconds per run and 60 runs per hour.

## Version

Version **1.9.0** · built-in skill, file `device-controller.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `phone`: an Android phone or tablet connected to a paired computer (adb): pages, apps, screenshots, taps and typing (“open YouTube on my phone”). Tools: `phone.list`, `phone.open_url`, `phone.launch_app`, `phone.screenshot` and 5 more
- `device`: the user's computers: opening apps, typing, screenshots, shutting down (“shut down my laptop”). Tools: `device.list`, `device.launch_app`, `device.open_url`, `device.network_info` and 14 more
- `network`: the network setup of a device (IP address, DNS, Wi-Fi) (“what's my ip address?”). Tools: `device.network_info`, `device.list`, `device.launch_app`, `system.connections` and 4 more
- `claude_code`: passing a task to Claude Code (“tell Claude Code to run the tests”). Tools: `device.operate`, `device.claude_code`, `device.list`
- `recipe`: tasks with a saved, tested procedure. Tools: `device.run_recipe`, `device.operate`, `device.list`
- `device_task`: one clear thing on a computer: open a site, app or document, click, type (“open YouTube”). Tools: `device.open_url`, `device.launch_app`, `device.operate`, `device.click_on` and 4 more

Simple requests work without an AI model, through quick steps with `phone.open_url`, `phone.launch_app`, `phone.screenshot`, `phone.info`, `phone.list`, `device.network_info`, `device.list`.

Some requests are answered directly, because they cannot be done: “play Elden Ring for me”, “beat the next boss for me”, “drive the car in the game for me”, “solve the captcha for me”, “get past the paywall on this site”, “crack the password of this account”, “format my d: drive”, “open YouTube on my phone”.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `device-controller.md`. The version
inside the app also has program code, so some of the behaviour described above is simpler here. Steps that can need
your approval ask every time.

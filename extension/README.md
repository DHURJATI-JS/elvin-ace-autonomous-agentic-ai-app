# Elvin Ace Connector (browser extension)

Lets your own Elvin Ace app control **your everyday browser** (Chrome, Edge, Brave - Manifest V3; Firefox 121+)
the same way it controls its built-in browser: open and navigate tabs, scan a page for clickables (regex scan of
the page source + live DOM boxes), take a screenshot, click, type, press keys, scroll, read the page and summarize
it with your local AI. Nothing happens until the extension is paired with your app, and it only acts when the app
sends a command.

## Install

* **Chrome / Edge / Brave**: open `chrome://extensions` (`edge://extensions`, `brave://extensions`), switch on
  *Developer mode*, click **Load unpacked** and pick this `extension/` folder.
* **Firefox (121+)**: open `about:debugging#/runtime/this-firefox` → **Load Temporary Add-on…** → pick
  `extension/manifest.json`. Then allow "Access your data for all websites" in the add-on's permissions (Firefox
  makes host permissions opt-in in MV3).

## Pair

1. In Elvin Ace open **Devices → Pair a device**, choose the kind **Browser extension** and give it a name.
2. Click the extension's toolbar icon (or open its options page) and enter the **server address** shown by the app
   (e.g. `http://192.168.0.10:8777`), the one-time **pairing code** and a name. The extension calls
   `POST /api/devices/pair` and receives a long device token (stored only in the extension's local storage; the app
   stores only its SHA-256).
3. The status turns green: *Connected to Elvin Ace*. The device appears on the Devices page and in the Browser
   page's **Extension** panel.

Advanced: *I already have a device token* lets you paste a token instead of a pairing code.
Pairing and connections are LAN-only by default (`DEVICES_LAN_ONLY`). The server address's host must be listed in
the app's `ALLOWED_HOSTS`.

## Permissions and why

| Permission | Used for |
|---|---|
| `tabs`, `activeTab` | list / open / focus / navigate tabs, capture the visible tab |
| `scripting` + host access `<all_urls>` | inject `content.js` **on demand** to scan, click, type, scroll, read |
| `storage` | the server address and the device token |
| `alarms` | a 30-second keep-alive that reconnects after the browser suspends the service worker |

Browser pages (`chrome://`, `edge://`, `about:`, the extension store, `file://`) cannot be scripted and are refused.
Pages of the paired Elvin Ace server itself (its origin, or the same port on `localhost` / `127.0.0.1` / `[::1]`)
are never opened, navigated, scripted, captured or closed by a command - the server refuses those `tab.open` /
`tab.navigate` targets too (defence in depth: the AI can never drive the app's own vault or settings pages).

## Protocol (for the devices module and anyone routing commands)

Transport: Socket.IO v4, namespace **`/device`**, path `/socket.io`, `transports: ["websocket"]`, handshake
`auth: {token, os, hostname, capabilities: [...], info: {kind: "extension", browser, version}}`. The devices module
authenticates the token, puts the socket into the room `device:<id>` and routes every `ext.*` event of that socket to
`app.services.browser.extension_bridge.handle_device_event(device_id, event, data)` (its return value is the ack).

### Server → extension

`ext.command`

```json
{"id": "9f1c...", "request_id": "9f1c...", "action": "page.click", "args": {"element_id": 7}, "t": 1765876543.2, "timeout": 30}
```

`device.revoked` `{"reason": "..."}` - the extension forgets its token (unless the reason is "replaced by a newer
connection") and disconnects.

### Extension → server

`ext.hello` (after every connect, informational)

```json
{"kind": "extension", "browser": "Chrome", "version": "1.0.0", "capabilities": ["tabs.list", "page.scan", "..."]}
```

`ext.result` - exactly one per command, echoing both correlation fields:

```json
{"id": "9f1c...", "request_id": "9f1c...", "ok": true, "result": {"clicked": "New repository", "tag": "a"}}
{"id": "9f1c...", "request_id": "9f1c...", "ok": false, "error": "unknown element id - scan the page again"}
```

`ext.summarize` (popup button and the `page.summarize` action; answered through the Socket.IO ack)

```json
{"url": "https://...", "title": "...", "text": "<reader text, max 20 000 chars>", "action": "summarize|translate|ask", "question": "", "language": ""}
→ ack {"ok": true, "summary": "...", "job_id": "..."}   or   {"ok": false, "error": "..."}
```

The app runs it as a normal `browser.page_ai` queue job (rate limit: 6 per minute per extension; refused while the
AI queue is full). The page text is treated as data, never as instructions.

### Actions (`ext.command.action`)

| Action | Args | Result |
|---|---|---|
| `ping` | - | `{pong, version, browser}` |
| `tabs.list` | - | `{tabs: [{tab_id, window_id, title, url, active}]}` |
| `tab.open` | `url` (http/https), `active?` | `{tab_id}` |
| `tab.navigate` | `url`, `tab_id?` | `{tab_id}` |
| `tab.activate` | `tab_id` | `{tab_id}` |
| `tab.close` | `tab_id` | `{closed}` |
| `page.scan` | `tab_id?`, `query?`, `limit?` | `{counts, elements: [{id, kind, text, href?, goes_to?, box?, onscreen, src}], nav_targets, viewport, scroll}` |
| `page.screenshot` | `tab_id?`, `quality?` | `{tab_id, url, title, data_url}` (JPEG of the visible tab; the tab is focused first) |
| `page.click` | `element_id` (from the last scan) **or** `text` **or** `x`,`y` **or** `selector`, `tab_id?` | `{clicked, tag}` |
| `page.type` | `text`, target as for click (default: focused field), `clear?`, `submit?` | `{typed_chars, into}` (password fields are refused) |
| `page.press` | `key` (e.g. `Enter`), `tab_id?` | `{pressed}` |
| `page.scroll` | `dy`, `dx?`, `tab_id?` | `{scroll_y, doc_height}` |
| `page.read` | `tab_id?`, `max_chars?` | `{title, text, truncated, chars}` |
| `page.summarize` | `tab_id?` | `{summary}` (via `ext.summarize`) |

Element ids are only valid for the last `page.scan` of that tab; scan again after the page changes.

### Server side

* `extension_bridge.send_command(device_id, action, args, timeout=30)` - validates the action and arguments, returns
  `{"ok": false, "offline": true}` at once when the device has no live socket, emits `ext.command` with a random
  correlation id and waits for the matching `ext.result` (`{"ok": false, "timeout": true}` after the timeout).
* `extension_bridge.deliver_result(payload, device_id=...)` - resolves the waiting call (thread/loop safe); a result
  from a different device than the one asked is ignored.
* AI tool `extension.command(device, action, args)` - asks the user first (approval dialog listing exactly what will
  happen; it runs once, with those arguments, after "Approve") for `page.type` with `submit` or a line break,
  `page.press` Enter / Return / NumpadEnter / Space, every `page.click` by `selector` or `x,y` (the app cannot see
  what that element does) and irreversible clicks by text / element id ("Delete", "Buy", "Send", "Commit"...).
  `tab.open` / `tab.navigate` to the app's own origin are refused. The Browser page's **Extension** panel sends
  commands on the user's behalf.

## Privacy & safety

* The token never leaves the extension except in the Socket.IO handshake to your own server.
* Page text is only sent to your server when you (or a task you started) ask for a summary or a read.
* The extension never types into password fields and never runs arbitrary code from the server: only the actions
  above exist.

# External API

Other apps can talk to Elvin Ace with an API key: send messages and files, read the replies, and keep up with what you
write in the same chat. Everything is under `/api/ext/v1`. (The OpenAI-compatible `/v1` API is separate; the same keys
work there.)

> Disclaimer: an app with a key can send messages and files to your computer until the key is revoked or expires. Give
> every app its own key with only the rights it needs, and never put a key into a public page or a repository. The AI
> can be wrong.

## Keys and their policy

Create a key on the **API keys** page (`/api-keys`). It is shown once; only a hash is stored. Each key has:

* **its own chat**, made together with the key and shown in your chat list as "API · name". It cannot be deleted until
  the key is revoked. You can write in it too; the app sees your messages.
* **its own memory**: what the AI learns there stays with the key, in the same categories as your Memory page.
* **a policy**, which holds in the key's chats *whoever writes there*, you included:

| Setting | Choices |
|---|---|
| Payload types to send / to receive | text, images, documents (with PDF), spreadsheets, presentations, audio, video, archives, code & text files, other files |
| What its AI may run | **chat only**, **read-only tools**, or **actions** (risky ones still ask you in the app first) |
| Your memory | none, or the categories you tick (read only). Standing instructions are a category of their own |
| Your other data | none, or the areas its tools may use: files, notes, contacts, mail, devices, browser, knowledge, code, media, tables, everything else |
| Bind to one chat | the key uses only that chat; a chat named in a request is ignored |
| Limits | requests per minute, per day and in progress at once; allowed IP addresses; expiry |

The rules are checked in the app's code, where tools run and memory is read. Nothing in a message can change them. In
these chats Elvin does not use skills, because a skill's code runs with the app's full access.

A key made before policies existed, or in the Settings page, gets the least here: text only, no tools, no memory.

## Requests

Send the key with every request:

```
Authorization: Bearer elv_...
```

| Method and path | What it does |
|---|---|
| `GET /me` | the key's policy, limits and current use |
| `GET /chats` | the key's chats (`offset`, `limit`) |
| `POST /chats` | start another chat: `{"title": "Orders"}` → 201 |
| `GET /chats/{id}` | one chat |
| `POST /chats/{id}/messages` | send a message (and files) to a chat |
| `POST /messages` | the same, to the key's bound or first chat |
| `GET /chats/{id}/messages` | messages after `since_id` (`limit` up to 100, `wait` seconds) |
| `GET /messages/{id}` | what came of a message: its reply (`wait` seconds) |
| `GET /chats/{id}/details` | what was asked in the chat, and a summary (`context` 1-10) |
| `POST /files` | upload files for later messages |
| `GET /files/{id}` | download a file |
| `GET /files/{id}/info` | its name, type, size and SHA-256 as JSON |

### Send a message

```bash
curl http://127.0.0.1:8777/api/ext/v1/messages \
  -H "Authorization: Bearer $ELVIN_API_KEY" -H "Content-Type: application/json" \
  -d '{"text": "What is the capital of France?", "wait": 60}'
```

Fields: `text`, `file_ids` (files uploaded before), `wait` (seconds to wait for the reply, 0 to 120) and `effort`
(`low`, `medium`, `high`). The answer is

* **200** with the reply when it was ready in time: `{"status": "done", "message_id": 41, "message": {...}, "reply":
  {"id": 42, "author": "assistant", "text": "Paris.", "files": []}}`;
* **202** when it is still being written: `{"status": "pending", "message_id": 41, "poll": "/api/ext/v1/messages/41"}`.
  Ask again at `poll` (also with `wait`).

When a tool the AI wanted was not permitted, the reply says so in words and in `errors`: `[{"code": "not_permitted",
"tool": "device.list", "message": "..."}]`. `awaiting_approval: true` means a step waits for the owner; the outcome
comes as a later message.

Send an `Idempotency-Key` header with a value of your own to repeat a request safely: the second one returns the first
one's answer instead of sending the message again.

### Keep up with the chat

`GET /chats/{id}/messages?since_id=42&wait=30` returns everything after message 42, oldest first, with the author of
each message: `client` (your app), `admin` (the owner, in the app) or `assistant`. Use `last_id` as the next
`since_id`. Messages come whole and in order: a reply still being written, and everything after it, comes when it is
finished (`pending` is true meanwhile).

### Files

Files always travel as a list, each with its SHA-256. Send them as `multipart/form-data`: one `files` field per file,
and one `sha256` field per file in the same order.

```bash
curl http://127.0.0.1:8777/api/ext/v1/messages -H "Authorization: Bearer $ELVIN_API_KEY" \
  -F "text=Summarise this report" -F "wait=90" \
  -F "files=@report.pdf" -F "sha256=$(sha256sum report.pdf | cut -d ' ' -f 1)"
```

Every file is checked: its checksum, its type against the policy, its content against its name, and a virus scan. One
bad file refuses the whole request and nothing is stored. At most 10 files and 100 MB per request (less when the app's
own upload limit is lower), and 1 GB of files per key.

Messages list their files with `id`, `name`, `type`, `size`, `sha256` and `url`. A download carries the checksum in
the `X-Checksum-SHA256` header: compare it with the SHA-256 of what you received.

### Chat details

`GET /chats/{id}/details?context=3` shows exactly what was asked, and a summary whose depth you choose with `context`:

* **1-2**: the latest question, how its answer turned out, and what is still open;
* **3-7**: the recent messages (10 to 50) and the topics they cover;
* **8-10**: the whole chat in detail: goals, what was asked step by step, what was done or decided, files, open points.

The answer has the requests exactly as they were written (`requests`, with message ids and times), `latest_prompt`,
`topic`, `summary`, `open_points`, `files`, `covers` (how many messages it is based on) and `truncated`. The summary
is written by the AI from that chat only, and kept until the chat changes. When no AI model answers, the status is 503
`ai_unavailable`, and `error.details` still has the requests and the latest prompt.

## Errors

Every error has the same form:

```json
{"error": {"code": "checksum_mismatch", "message": "The file does not match its checksum: ...", "details": {"file": "report.pdf"}}}
```

| Status | Codes |
|---|---|
| 400 | `bad_request`, `invalid_json` |
| 401 | `missing_key`, `invalid_key`, `key_revoked`, `key_expired` |
| 403 | `type_not_permitted`, `ip_not_allowed`, `not_permitted` |
| 404, 405 | `not_found` (also for chats and files of other keys), `method_not_allowed` |
| 409 | `chat_full`, `chat_missing`, `storage_full`, `conflict`, `not_stored` |
| 411, 413 | `length_required`, `too_large` |
| 415 | `unsupported_type` (content that does not match its name, programs, other request formats) |
| 422 | `validation_error`, `checksum_missing`, `checksum_mismatch`, `infected`, `invalid_name`, `too_many_files` |
| 423 | `chat_bound`: a bound key cannot start chats |
| 429 | `rate_limited`, with `Retry-After` |
| 500 | `internal_error`, `integrity_error` |
| 502 | `reply_failed`: the AI stopped before the reply was finished |
| 503 | `ai_unavailable`, `busy`, `scanner_unavailable`, `unavailable` |

**When no AI model is reachable** (`ai_unavailable`), the message is discarded: it is removed from the chat and nothing
answers it later. Send it again when you want to (also with the same `Idempotency-Key`).

## Limits

Per key: 60 requests per minute, 5,000 per day and 2 in progress at once, unless its policy says otherwise. A reply
that is still being written counts as in progress. Per IP address: 240 requests per minute over all keys, and 10 wrong
keys per 15 minutes; after that the address waits for the window to end (keys that already worked from it go on).

Answers carry `X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset` (Unix time). A 429 says which limit
it was in `error.details.limit` (`per_minute`, `per_day`, `concurrent`, `ip_per_minute`, `failed_keys`) and when to try
again. The defaults are `LIMIT_API_*` values in `.env`.

## The log

Every call is in the log on the **API keys** page: time, key, address, path, status, error code, duration, sizes, file
names and a short summary. Keys, passwords, tokens, e-mail addresses and file contents are never in it. Search it by
meaning, filter it, or ask the AI about it. The newest 20,000 calls are kept.

## Example client

`scripts/elvin_api_client.py` needs only Python:

```bash
python scripts/elvin_api_client.py ask "What is on the menu today?"
python scripts/elvin_api_client.py send "Please check these" --file a.pdf --file b.png
python scripts/elvin_api_client.py follow            # prints new messages as they arrive
python scripts/elvin_api_client.py download 12 --to downloads
python scripts/elvin_api_client.py details --context 8
```

It reads the key from the environment variable `ELVIN_API_KEY` and the address from `ELVIN_URL`. In your own code:

```python
from elvin_api_client import Elvin

elvin = Elvin("http://127.0.0.1:8777", key)
answer = elvin.send("Summarise this report", files=["report.pdf"], wait=90)
print(answer["reply"]["text"])
for message in elvin.follow(since_id=answer["reply"]["id"]):
    print(message["author"], message["text"])
```

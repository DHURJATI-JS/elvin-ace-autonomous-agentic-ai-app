# Social guard

> Checks e-mail and chat messages for scams, ads and manipulation, and sends messages only after you confirm them.

## What it does

- Scans your inbox, and your chats on WhatsApp Web or Telegram Web in the built-in browser, where you log in yourself
  with the QR code.
- Checks a message you paste and shows which techniques it matches, with a score and the reasons.
- Prepares a WhatsApp or Telegram message and sends it after you approve.
- Blocks people after you approve: an e-mail address, a whole domain, a phone number or a social media handle. When a
  stranger clearly sends scams, spam or abuse, it asks you once, with short quotes.
- Keeps the reason with every block, encrypted: your own words, what it saw in their messages, or else your request. “Why
  did you block Rahul?” is answered from it later.
- Learns a new manipulation trick you describe, after you confirm it.

If your profile lists sensitivities such as PTSD or OCD, harmful messages are hidden straight away. You can always bring
them back, and one dialog asks whether to block those contacts.

## When the AI uses it

When you want to check messages, send one on WhatsApp or Telegram, or block a sender.

- “Scan my inbox for scams and promotions”
- “Is this WhatsApp message a scam?” (paste the message)
- “Send 'running late' to Alex on Telegram”
- “Block this sender for spam”

The chat also answers “who have I blocked?” and “unblock …” directly.

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `task` | text: scan_email, scan_social, check, send or block | yes | What to do |
| `platform` | text: whatsapp, telegram, email, phone, instagram, x or facebook | no | Where the message or sender is. Scanning and sending work on WhatsApp and Telegram only; checking a pasted message and blocking work for all |
| `contact` | text, up to 200 characters | no | Contact name or number |
| `text` | text, up to 4,000 characters | no | The message to check or send |
| `address` | text, up to 300 characters | no | Address or handle to block |
| `reason` | text, up to 300 characters | no | Why it should be blocked |

**You get:** the checked messages with a label, a score and the reasons; or an approval dialog for a message or a block.

## What needs approval

- `social.send`: every message. The dialog shows the platform, the contact and the exact text; after you approve, it is
  typed into the chat and checked that it appears there.
- `guard.block_sender` and `people.block`: every block, also the batch of contacts whose messages were hidden. The
  dialog shows who, why and what happens.

No password is needed.

## Limits and safety

- Detection is heuristic: it can flag a harmless message or miss a bad one, so it always shows why.
- Nothing is sent, blocked or deleted without your approval, and hidden messages can be restored.
- At most 10 social messages and 50 blocks per day (`LIMIT_SOCIAL_POSTS_PER_DAY`, `LIMIT_BLOCKS_PER_DAY`).
- Blocked mail goes to your provider's spam folder and is never deleted. Mail → Blocked people lists everyone and has the
  switch for blocking obvious spam without asking. It is off by default and never touches your contacts.
- On WhatsApp, Telegram, Instagram and X it presses the site's own Block, only where you are logged in to the built-in
  browser. If you are not, or the site looks different, it says so and shows the steps. It never logs in for you.
- WhatsApp and Telegram need the built-in browser and the internet.
- Run limits: at most 5 steps, 600 seconds per run and 60 runs per hour.

## Version

Version **1.1.2** · built-in skill, file `social-guard.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `social`: messages on social media and messengers (“send a WhatsApp message to Ana”). Tools: `social.scan`, `social.send`, `people.block`, `people.unblock` and 2 more
- `scam`: checking a message for scams, phishing and manipulation (“is this a scam?”). Tools: `scam.check`, `knowledge.match`, `knowledge.search`, `guard.scan_inbox`
- `people`: blocking and unblocking people, and the block list (“block this spammer”). Tools: `people.block`, `people.unblock`, `people.blocked`, `contacts.find`

Simple requests work without an AI model, through quick steps with `people.block`, `scam.check`, `knowledge.match`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `social-guard.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.

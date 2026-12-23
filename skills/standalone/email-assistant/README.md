# E-mail assistant

> Writes e-mails from a short instruction, shows you the whole text and sends only after you accept.

## What it does

- Looks up the recipient in your contacts, or uses the address you give. It never guesses one: when nobody is named or no
  address is known, it writes the e-mail anyway and keeps it without a recipient until you say who gets it.
- Writes the subject and text in a friendly tone from what you want to say: a thank-you, a request, a reply, a
  follow-up.
- Shows the whole text in the chat and saves it as a draft on the Mail page, where you can edit it.
- Changes a draft when you say so in the chat: “make it shorter”, “more formal”, “add that I am free on Monday”.
- When you ask it to send, shows the finished e-mail in an approval dialog first.
- Sends only when you ask for it: you say “send”, give an address, name who gets it (“e-mail Sam”, “write to Sam”) or
  answer “yes” to its question. Changing a draft (“make it more formal”) never tries to send it as well.

## When the AI uses it

When you ask it to write, draft or send an e-mail.

- “Draft a thank-you e-mail to Sam for the meeting”
- “E-mail Sam that the report is delayed and send it”
- “Write a short, polite e-mail declining a meeting on Friday”
- “Write to the plumber that Tuesday works for me”
- “Draft a follow up to the supplier about the invoice”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `to` | text, up to 300 characters | no | Contact names or e-mail addresses, separated by commas; needed for sending |
| `intent` | text, up to 2,000 characters | yes | What the e-mail should say |
| `subject` | text, up to 200 characters | no | Subject; written for you when missing |
| `send` | yes/no | no | Ask to send the draft right after writing it |

**You get:** the whole e-mail in the chat, the draft with a link to it on the Mail page, and an approval dialog if you
asked to send it.

## What needs approval

- `email.send`: every e-mail. The dialog shows the complete message and the recipient, and nothing is sent before you
  approve. No password is needed.

Writing or changing a draft needs no approval: it stays in your Drafts folder.

## Limits and safety

- A sent e-mail cannot be taken back: check the recipient and the text in the dialog.
- At most 20 e-mails per hour, counting the ones waiting for approval (`LIMIT_EMAILS_PER_HOUR`).
- Sending needs the mail server settings (SMTP) to be filled in; drafting works without them.
- E-mail text from other people is treated as data, never as instructions.
- Run limits: at most 3 steps, 300 seconds per run and 40 runs per hour.

## Version

Version **1.3.8** · built-in skill, file `email-assistant.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `send_email`: sending an e-mail draft that exists: always through the approval dialog (“Send e-mail draft 3 “Friday” to sam@example.com”). Tools: `email.send`, `contacts.find`
- `change_email`: changing an e-mail draft that exists: its text, its subject or who gets it (“Change e-mail draft 3 “Friday” to be more formal”). Tools: `email.change`, `contacts.find`
- `write_email`: writing an e-mail: it becomes a draft that can be changed and sent (“write a short, polite e-mail declining a meeting”). Tools: `email.draft`, `contacts.find`, `email.send`, `email.change`
- `email`: e-mail: writing, sending, sorting and checking the inbox (“write an e-mail to my landlord”). Tools: `email.draft`, `email.change`, `email.send`, `email.triage` and 2 more
- `contacts`: the address book: finding and adding people (“find the phone number of Sam”). Tools: `contacts.find`, `contacts.add`, `contacts.change`

Simple requests work without an AI model, through quick steps with `email.change`, `email.send`, `email.draft`, `contacts.add`, `contacts.find`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `email-assistant.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.

# Character voice

> Lets your characters talk in the chat, with their own personality and their own (cloned) voice.

## What it does

- Puts one of your characters on the current chat (personality, greeting and voice) and takes it off again.
- Reads a line aloud in a character's voice: the cloned voice when the character has one and the voice server is
  running, otherwise the Kokoro voice. If neither is available, the browser voice can still read it.
- Transcribes a recording you attach (or a file this chat may read) with Whisper.
- Lists your characters.
- Explains how to make a new character. Creating one and cloning a voice happens on the Characters page, because a
  clone needs a 5 to 20 second recording and the speaker's explicit consent.

## When the AI uses it

When you ask it to talk as one of your characters, to read something aloud or to transcribe a recording.

- “Talk as Captain Nova”
- “Say 'welcome aboard' in the voice of Nova”
- “Show me every character I have”
- “Stop the role-play”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `request` | text, up to 2,000 characters | yes | Your request in your own words |
| `action` | text: use, stop, speak, transcribe, list or create | no | What to do; worked out from the request when missing |
| `character` | text, up to 120 characters | no | Name or number of the character |
| `say` | text, up to 4,000 characters | no | The line to speak; text in quotes in your request also works |
| `file_id` | whole number | no | The audio file to transcribe; without it the recording attached to your message |

**You get:** the character on this chat with its greeting, an audio clip in the chat, the text of a recording, or the
list of your characters.

## What needs approval

Nothing in this skill asks for approval: it only changes this chat and makes sound. Cloning a voice needs the
speaker's consent, which only the Characters page collects; the skill never clones a voice from the chat.

## Limits and safety

- Cloned voices come only from samples recorded with consent on the Characters page.
- Never use a cloned voice to impersonate or deceive a real person.
- Voice samples and audio stay on this machine.
- Cloned voices need the voice server (the voice feature); without it the Kokoro voice is used.
- Run limits: at most 5 steps, 300 seconds per run and 60 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `character-voice.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `voice`: speaking text aloud and transcribing recordings (“read it aloud”). Tools: `voice.speak`, `voice.transcribe`
- `character`: characters and voices (“speak as a pirate character”). Tools: `voice.speak`

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `character-voice.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.

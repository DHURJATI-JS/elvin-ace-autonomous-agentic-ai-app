# Mood companion

> Plans your day around how you feel, and finds music and videos that fit your mood.

## What it does

- Plans today from your current mood, open to-dos, reminders, recent chats and preferences.
- Plays music or a video that fits: your media library first, then YouTube, on this device or another one.
- Finds videos, or simply suggests what could help right now.

Your mood comes from what you said in the last six hours. When you say you feel better, an older tense or sad mood no
longer counts.

## When the AI uses it

When you ask what to do today, need cheering up or calming down, or want music for your mood.

- “What should I do today?”
- “I'm stressed, play something calming on my laptop”
- “Show me some videos to cheer me up”
- “Help me relax for ten minutes”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `request` | text, up to 2,000 characters | yes | Your request in your own words |
| `action` | text: today, play, videos or suggest | no | What to do; worked out from the request when missing |
| `mood` | text, up to 60 characters | no | The mood to aim for, for example calm or uplifting |
| `query` | text, up to 300 characters | no | What to play or search for |
| `kind` | text: music or video | no | Music or video |
| `device` | text, up to 120 characters | no | Play it on this paired device |

**You get:** a gentle plan for the day, something playing or a link to play, or a few suggestions from your library and
YouTube.

## What needs approval

Nothing to plan, search or play. Playing on another computer works only on devices you paired.

## Limits and safety

- Not a medical or mental-health service. If you feel unsafe, contact your local emergency services or a crisis line.
- It never diagnoses, and it is careful with topics you listed as sensitive.
- Moods, health and other personal details stay on this PC. Searching YouTube needs the internet.
- Run limits: at most 4 steps, 300 seconds per run and 60 runs per hour.

## Version

Version **1.1.0** · built-in skill, file `mood-companion.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `media_play`: playing music, videos, radio or podcasts (“play some relaxing music”). Tools: `media.play`, `media.search_videos`
- `video_search`: finding videos to watch (“recommend some youtube clips about chess”). Tools: `media.search_videos`, `media.play`
- `mood`: what to do today and how to feel better (“what should I do today?”). Tools: `mood.today`, `media.play`, `media.search_videos`, `memory.search`

Simple requests work without an AI model, through quick steps with `media.play`, `media.search_videos`, `mood.today`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `mood-companion.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.

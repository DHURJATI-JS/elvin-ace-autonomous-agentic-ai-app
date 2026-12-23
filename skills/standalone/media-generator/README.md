# Media generator

> Makes images and music on your own PC, and works out from your request whether you want a picture, a song or both.

## What it does

- Makes pictures with FLUX: posters, logos, illustrations, wallpapers, slide backgrounds.
- Composes music with ACE-Step 1.5: songs, beats, jingles, with or without vocals.
- For a song with cover art it makes the music first and then the cover, so the graphics card changes models only once.
- Deletes songs, pictures and videos of the media library when you say so: by title, “the last three”, “from yesterday”,
  “all”, or “delete it” right after one was made. They go to the recycle bin; “bring it back” restores them.
- Decides clear requests by rules and lets the AI settle unclear ones; a choice you state yourself always wins.

Results are saved in the media library and shown in the chat. Playing music you already have is done by the Mood
companion instead.

## When the AI uses it

When you ask it to make a picture, a logo, a song or a beat, or to delete one.

- “Make a portrait poster image of a neon city at night”
- “Compose a calm lo-fi beat for studying”
- “Make a song about rain with cover art”
- “Design a simple logo for my bakery”
- “Delete the song Calm Piano”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `request` | text, up to 2,000 characters | yes | What to create, in your own words |
| `mode` | text: image, music, both or auto | no | What to make; auto decides from the request |
| `count` | whole number, 1 to 4 | no | Number of images |
| `aspect` | text: square, landscape, portrait or slide | no | Image shape |
| `duration` | whole number, 10 to 240 | no | Song length in seconds |
| `instrumental` | yes/no | no | Music without vocals |
| `lyrics` | text, up to 4,000 characters | no | Words of the song |
| `title` | text, up to 120 characters | no | Title of the result |
| `purpose` | text, up to 200 characters | no | What the image is for, for example a poster |

**You get:** the images and a playable audio clip in the chat, also saved in the media library.

## What needs approval

- `media.delete`: every time. The dialog lists each song, picture or video with a tick; only what stays ticked goes to the
  recycle bin.

Making something needs no approval: it only creates new files on this PC.

## Limits and safety

- Needs the image runtime (FLUX) for pictures and the music runtime (ACE-Step) for music. If one is not installed, it
  says so and still makes the other.
- The graphics card is used by one model at a time, so other AI work waits a moment.
- No real person's likeness or voice is imitated on purpose.
- Generated media can contain mistakes or resemble existing works: check the rights before you use it commercially.
- Run limits: at most 4 steps, 900 seconds per run and 30 runs per hour.

## Version

Version **1.2.1** · built-in skill, file `media-generator.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `media_delete`: deleting songs, pictures and videos of the media library (“delete the song Calm Piano”). Tools: `media.delete`, `media.library`
- `music_gen`: making music: songs, beats, melodies and jingles (“make a lofi beat for studying”). Tools: `music.generate`
- `image_gen`: making pictures: illustrations, logos, posters and covers (“draw me a cat”). Tools: `image.generate`
- `media_both`: making music together with its picture (“a song about rain with cover art”). Tools: `image.generate`, `music.generate`

Simple requests work without an AI model, through quick steps with `media.delete`, `image.generate`, `music.generate`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `media-generator.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.

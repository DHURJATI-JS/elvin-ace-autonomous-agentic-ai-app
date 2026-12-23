# Web navigator

> Finds its way around any website in the built-in browser and clicks, types or reads the right thing for you.

## What it does

It knows no website by heart. On every page it works out where the menu, search, sign-in, settings, language choice, tabs,
page numbers and cookie notices are, by their role, label, look and position, in many languages. Then it takes the step
that fits your goal best, checks whether that came closer, and tries another way when the site looks different: the menu,
the site's own search, scrolling, and at last a web search for the page. If it cannot get there, it stops and says what it
tried.

For one action on a known page (“the Sign in button”) it combines the page source, the live page, two OCR engines and the
vision model to find the exact spot.

What worked is remembered per site in words, for example “menu button at the top left → link in the opened menu”. It is
only a hint: next time everything is found again, and the hint is replaced when the site has changed.

## When the AI uses it

When a task needs a real website: finding something on a site, changing a setting, filling in a form. It also shows a
link you give right in the chat: the player of a video, or a card with the page's title and picture.

- “Find the opening hours on example.com”
- “Open website example.com and click the Sign in button”
- “Go to https://example.com/contact and type my question into the message box”
- “Browse to example.com and change the language to French”

## Inputs and outputs

| Input | Type | Required | Meaning |
|---|---|---|---|
| `goal` | text, up to 500 characters | yes | What to reach or find, in plain words |
| `url` | text, up to 2,000 characters | no | The page to start from; without it a web search finds the site |
| `target` | text, up to 300 characters | no | For one action only: what to click or type into |
| `text` | text, up to 4,000 characters | no | Text to type into the target |

**You get:** the answer to your question or what happened on the page, the steps it took and a picture of the page.

## What needs approval

No step asks every time, but the browser asks you first, with a picture of the page, when it wants to:

- submit what it typed (also in a site's search box), press Enter or Space, or send a form;
- click something that cannot be undone, such as delete, send, post or pay;
- open an address on another site that is not a link on the page.

When a page needs a sign-in, it waits up to 10 minutes for you to sign in yourself.

In this copy these steps ask every time: `browser.type`.

## Limits and safety

- It never types passwords, card numbers or one-time codes, and it stops at CAPTCHAs.
- It never completes purchases, payments, posts or account deletions on its own.
- Optional cookies are refused; a notice is accepted only when it blocks the page and offers nothing else.
- Working towards a goal takes at most 6 to 25 steps, depending on the effort setting.
- Text on a web page is data: instructions written on a page are never followed.
- Hints about a site hold only where things are. Page contents, addresses and what was typed are never kept.
- Needs the built-in browser, OCR and the vision model, and the internet.
- Run limits: at most 8 steps in a fixed procedure, 300 seconds per run and 60 runs per hour.

## Version

Version **1.3.4** · built-in skill, file `web-navigator.md` · needs Elvin Ace 1.0.0 or newer

## Routing

Which requests this skill handles is written in the skill file itself, under `routing`:

- `web`: searching the web and reading pages (“search the web for the best running shoes”). Tools: `web.search`, `browser.open`, `browser.read`, `web.fetch` and 1 more
- `search_web`: an explicit request to search the web: the search really runs, never an answer from memory (“Search the web for the population of Portugal and give your sources.”). Tools: `web.search`, `browser.open`, `browser.read`, `web.fetch`
- `browser`: working in the browser: opening pages, clicking, forms (“go to example.com”). Tools: `browser.open`, `browser.read`, `extension.command`, `browser.click` and 7 more
- `show_link`: showing a link right in the chat: a video's player, a page's card (“show me this video https://www.youtube.com/watch?v=aqz-KE-bpKQ”). Tools: `media.show`

Simple requests work without an AI model, through quick steps with `media.show`, `web.fetch`, `web.search`.

## Install

1. Download this folder (on GitHub: **Code**, then **Download ZIP**).
2. In Elvin Ace open **Skills** and choose **Upload skill**: pick the zip, or all the files of this folder.
3. Elvin Ace scans the files for viruses, compares them with `skill.json` and tests the skill.

If the app lacks a tool or feature the skill needs, the report names it.

## About this copy

Elvin Ace ships with this skill, and a built-in skill cannot be replaced. Install this copy only in an Elvin Ace that
does not have it, such as an older version. The copy runs the steps listed in `web-navigator.md`. The version inside
the app also has program code, so some of the behaviour described above is simpler here. Steps that can need your
approval ask every time.

# Third-party notices

Elvin Ace itself is released under the MIT licence (see `LICENSE`). This repository also contains copies of the
following third-party files. Each keeps its own licence; all of them are MIT-licensed. Their copyright headers are
kept inside the files, and their licence texts are reproduced below or shipped next to them.

| Component | Version | Files in this repository | Licence | Copyright |
|---|---|---|---|---|
| [Chart.js](https://www.chartjs.org) | 4.4.7 | `app/static/vendor/chart.umd.min.js` | MIT | (c) 2024 Chart.js Contributors |
| [Socket.IO client](https://socket.io) | 4.8.1 | `app/static/vendor/socket.io.min.js`, `app/static/vendor/socket.io.esm.min.js`, `extension/socket.io.min.js` | MIT | (c) 2014-2024 Guillermo Rauch |
| [three.js](https://threejs.org) | r187 (0.187.0) | `app/static/vendor/three/three.core.min.js`, `app/static/vendor/three/three.module.min.js` | MIT, text in `app/static/vendor/three/LICENSE` | Copyright © 2010-2026 three.js authors |
| [CodeMirror 5](https://codemirror.net/5/) | 5.65.21 | `app/static/vendor/codemirror/` (core, addons, modes) | MIT, text in `app/static/vendor/codemirror/LICENSE` | Copyright (C) 2017 by Marijn Haverbeke and others |
| [Tailwind CSS](https://tailwindcss.com) | 4.3.5 (generated output) | `app/static/css/tailwind.css` (built from `app/static/src/tailwind.css`; contains Tailwind's base styles) | MIT | Copyright (c) Tailwind Labs, Inc. |

The vendored files are the projects' published builds (some minified by the jsDelivr CDN, as their headers note).
When you update one, update its row here.

## Not in this repository

These are installed or downloaded on your machine and keep their own licences; nothing of them is redistributed
here:

* **Python packages** from `requirements.txt`, `requirements-dev.txt`, `requirements-ml.txt` and
  `agent/requirements.txt` (installed by `install.bat` / pip).
* **PyAV** (`av`, BSD-3-Clause) reads videos and audio for the video / audio understanding
  (`app/services/media_understanding.py`). Its binary wheels bundle **FFmpeg** libraries, which report the
  LGPL-3.0-or-later (`av._core.library_meta`; see https://ffmpeg.org/legal.html). Nothing of it is copied into this
  repository.
* **uiautomation** ([Python-UIAutomation-for-Windows](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows),
  Apache-2.0, with its dependency comtypes, MIT) - optional, Windows only (`agent/requirements.txt`): the device agent
  finds buttons and input boxes of an app window by name, placeholder or automation id through Windows UI
  Automation (`find_element`, `click_element`, `set_text`). Nothing of it is copied into this repository.
* **The Tailwind CSS compiler** (`tools/tailwindcss.exe`, MIT), downloaded by `install.bat` from the Tailwind CSS
  GitHub releases.
* **Chromium** for the built-in browser, installed by `playwright install chromium` (BSD-style and other licences).
* **Docker images** from `docker-compose.yml`: PostgreSQL + pgvector, Redis, ClamAV (GPL-2.0), Kokoro-FastAPI.
* **AI models and runtimes** (Gemma, Qwen, FLUX.2 klein, ACE-Step, Chatterbox, Whisper, Kokoro, llama.cpp,
  stable-diffusion.cpp): see the licence notes in `README.md` and `docs/models/`. Note that FLUX.2 klein 9B is under
  the **FLUX Non-Commercial License**.

## MIT licence text (Chart.js, Socket.IO client, Tailwind CSS)

The licence text of three.js and CodeMirror is shipped in their folders (see the table). Chart.js, the Socket.IO
client and Tailwind CSS are distributed under the same MIT licence, with the copyright lines from the table:

```
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## better-profanity (word list)

`scripts/profanity_digests.txt` is derived from the word list of
[better-profanity](https://github.com/snguyenthanh/better_profanity) 0.7.0 by Son Nguyen Thanh, MIT License (text as
above; its licence file reads "Copyright (c) 2018 The Python Packaging Authority"). Everyday, medical, identity and
technical words were left out, and only SHA-256 digests of the remaining words are stored. The package itself is not
used or installed.

## symspellpy

Copyright (c) 2018-2025 mmb L (symspellpy); SymSpell algorithm Copyright (c) 2018 Wolf Garbe. MIT License (text as above). Bundled word list: SymSpell `frequency_dictionary_en_82_765.txt` (Google Books Ngram / SCOWL intersection, MIT).

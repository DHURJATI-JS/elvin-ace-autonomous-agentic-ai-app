"""Media feature: FLUX images, ACE-Step 1.5 music, the media library, characters with cloned voices, speech in/out
and the mood companion.

Modules (all auto-imported at startup, so their job handlers register themselves):

* ``common``      - runtime HTTP client, workspace storage (WorkspaceFile + MediaItem), thumbnails, progress reporter
* ``images``      - FLUX (stable-diffusion.cpp sd-server) image generation + the ``media.image`` job
* ``music``       - ACE-Step 1.5 music generation (+ optional cover art) + the ``media.music`` job
* ``intent``      - decides image / music / both from a free-text request and builds good prompts (``media.auto``)
* ``library``     - media library queries, uploads, registration of workspace files and YouTube links
* ``voice``       - Whisper turbo transcription, cloned-voice TTS (voice server), Kokoro TTS, the speak fallback chain
* ``characters``  - characters (persona + greeting + avatar + default or cloned voice) with consent + validation
* ``youtube``     - YouTube search results parsed with regex (via safe_http) + thumbnail proxy
* ``mood``        - mood companion: mood-based playback/suggestions and the "what should I do today" plan
"""

from __future__ import annotations

__all__: list[str] = []

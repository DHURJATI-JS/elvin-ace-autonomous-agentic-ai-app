"""The built-in browser: a literal Chromium (Playwright) shared by the user and the AI.

Modules
* ``runtime``    - Chromium in its own thread/event loop: one persistent profile for the tabs (cookies and sign-ins
  survive restarts), a throw-away context for private tabs, live JPEG stream, ordered input relay
* ``channels``   - which Chromium build is launched (bundled new-headless Chromium; Edge / Chrome on request)
* ``blockpage``  - is a page a site's anti-bot block / challenge? (URL, title, status, in-page markers)
* ``engines``    - the address bar's search engines (per-user setting)
* ``proxy``      - in-process HTTP/HTTPS CONNECT proxy: DNS pinned, public IPs only (SSRF / DNS-rebinding safe)
* ``netguard``   - URL rules for navigations and sub-requests (schemes, hosts, ports), ad & tracker blocking
* ``blocklist``  - built-in ad / tracker host list
* ``scanner``    - regex scan of the page source + live-DOM interactive elements with boxes, merged + numbered
* ``ocr``        - RapidOCR (+ Tesseract when installed) word boxes
* ``fusion``     - DOM/regex/OCR fusion, fuzzy text + IoU, ambiguity detection, irreversible-click rules
* ``grid``       - Pillow overlay: numbered boxes + square grid cells over the screenshot
* ``reader``     - reader mode (clean article text)
* ``page_context`` - a page sent along with a chat message (the AI panel) and what each answer used (references)
* ``selectors``  - builds stable CSS selectors for a clicked element and makes any selector safe to inject
* ``element_blocker`` - "Hide element": pick an element, preview what matches, the saved rules per site
* ``navmap``     - navigation map of any page: menu, search, sign-in, settings, cookie notice... (``nav_words.json``)
* ``site_hints`` - what worked on a web site, remembered in words as a hint for the next visit
* ``stream``     - pacing of the live view: which frame goes to which viewer, and how good it is
* ``page_rules`` - hidden elements + focus mode (``focus_rules.json``), applied to every page as it loads
* ``service``    - high-level operations used by tools, routes and skills (logging, history, approvals)
* ``downloads``  - download pipeline (size cap, executables refused, ClamAV, workspace ``downloads/``)
* ``websearch``  - ``web.search`` (DuckDuckGo HTML) and ``web.fetch`` (reader text), via safe_http
* ``products``   - product extraction (JSON-LD/meta/DOM/OCR/vision) + price tracking
* ``extension_bridge`` - commands to the browser extension over the ``/device`` namespace
* ``jobs``       - queue handlers (page AI, product checks, chart questions)

Web content is always treated as DATA, never as instructions.
"""

__all__: list[str] = []

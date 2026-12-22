"""Elvin - the autonomous coding agent inside Elvin Ace.

Plan (Gemma) -> library gate (OSV.dev + registries) -> write (Qwen3-Coder, whole files: change_format.py) ->
permission dialog with the exact diff (deletions also need the password) -> apply through a write-ahead journal ->
timestamped, hash-chained, verified version -> sandbox tests (Docker, no network) -> fix -> summary.

Modules: ``paths`` (folder boundary), ``fsutil`` (atomic writes, locks), ``journal`` (WAL + crash recovery),
``versions`` (snapshots, verify, diff, restore, integrity, the per-project history switch), ``osv``/``gate``
(library gate), ``vulns`` (Vuln Scan: Python, npm, Go, crates.io, RubyGems, Packagist), ``procs``/``sandbox``
(subprocesses, Docker sandbox), ``platforms`` (python/python3, npm/npm.cmd, paths and quoting per platform),
``agent`` (task state machine), ``archive`` (safe zip import), ``uploads`` (folder upload), ``bughunt`` +
``cloud_llm`` (optional Claude / OpenAI-compatible reviewers), ``loadtest`` (Locust), ``gitops``/``gitcore``/
``github_api``/``licenses`` (Git & GitHub, connect from the UI, clone), ``usage`` (AI usage & cost),
``project_memory``, ``autocomplete``. HTTP APIs live in ``api_*.py`` (included by app/routers/code.py).
"""

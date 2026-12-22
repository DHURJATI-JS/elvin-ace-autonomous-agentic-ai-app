"""Licence detection for cloned repositories and the terms the user must agree to before an import.

``detect(text)`` recognises the common open-source licences from their characteristic wording (or an SPDX
identifier); ``terms_for(ids, ...)`` returns one checkbox per obligation of those licences plus general terms
(README usage terms, unsafe code, the user's own responsibility). A repository without a licence is "all rights
reserved": the terms then only allow reading/evaluating the code. These summaries are aids, not legal advice.
"""

from __future__ import annotations

import re
from typing import Any

LICENSES: dict[str, dict[str, str]] = {
    "MIT": {"name": "MIT License", "kind": "permissive"},
    "ISC": {"name": "ISC License", "kind": "permissive"},
    "Apache-2.0": {"name": "Apache License 2.0", "kind": "permissive"},
    "BSD-2-Clause": {"name": "BSD 2-Clause \"Simplified\" License", "kind": "permissive"},
    "BSD-3-Clause": {"name": "BSD 3-Clause \"New\" License", "kind": "permissive"},
    "GPL-2.0": {"name": "GNU General Public License v2.0", "kind": "copyleft"},
    "GPL-3.0": {"name": "GNU General Public License v3.0", "kind": "copyleft"},
    "AGPL-3.0": {"name": "GNU Affero General Public License v3.0", "kind": "copyleft"},
    "LGPL-2.1": {"name": "GNU Lesser General Public License v2.1", "kind": "weak-copyleft"},
    "LGPL-3.0": {"name": "GNU Lesser General Public License v3.0", "kind": "weak-copyleft"},
    "MPL-2.0": {"name": "Mozilla Public License 2.0", "kind": "weak-copyleft"},
    "EPL-1.0": {"name": "Eclipse Public License 1.0", "kind": "weak-copyleft"},
    "EPL-2.0": {"name": "Eclipse Public License 2.0", "kind": "weak-copyleft"},
    "BSL-1.0": {"name": "Boost Software License 1.0", "kind": "permissive"},
    "Unlicense": {"name": "The Unlicense (public domain)", "kind": "public-domain"},
    "CC0-1.0": {"name": "Creative Commons Zero v1.0 Universal (public domain)", "kind": "public-domain"},
    "unknown": {"name": "Unrecognised licence", "kind": "unknown"},
    "none": {"name": "No licence: all rights reserved", "kind": "none"},
}

#: SPDX identifiers (as written in "SPDX-License-Identifier:" lines or package metadata) -> our ids
_SPDX = {
    "mit": "MIT", "isc": "ISC", "apache-2.0": "Apache-2.0", "bsd-2-clause": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause", "gpl-2.0": "GPL-2.0", "gpl-2.0-only": "GPL-2.0", "gpl-2.0-or-later": "GPL-2.0",
    "gpl-2.0+": "GPL-2.0", "gpl-3.0": "GPL-3.0", "gpl-3.0-only": "GPL-3.0", "gpl-3.0-or-later": "GPL-3.0",
    "gpl-3.0+": "GPL-3.0", "agpl-3.0": "AGPL-3.0", "agpl-3.0-only": "AGPL-3.0", "agpl-3.0-or-later": "AGPL-3.0",
    "lgpl-2.1": "LGPL-2.1", "lgpl-2.1-only": "LGPL-2.1", "lgpl-2.1-or-later": "LGPL-2.1", "lgpl-2.1+": "LGPL-2.1",
    "lgpl-3.0": "LGPL-3.0", "lgpl-3.0-only": "LGPL-3.0", "lgpl-3.0-or-later": "LGPL-3.0", "lgpl-3.0+": "LGPL-3.0",
    "mpl-2.0": "MPL-2.0", "epl-1.0": "EPL-1.0", "epl-2.0": "EPL-2.0", "bsl-1.0": "BSL-1.0",
    "unlicense": "Unlicense", "cc0-1.0": "CC0-1.0",
}

_SPDX_LINE = re.compile(r"SPDX-License-Identifier:\s*([A-Za-z0-9.+-]+)")
_WS = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _WS.sub(" ", (text or "").replace(" ", " ")).strip().lower()


def _gnu_version(t: str, family: str) -> str | None:
    """Version of a GNU licence mentioned in normalised text ``t`` ("version 3, 29 june 2007" / "either version 2")."""
    m = re.search(family + r".{0,200}?version (\d(?:\.\d)?)", t) or re.search(r"either version (\d(?:\.\d)?)", t)
    return m.group(1) if m else None


def detect(text: str | None) -> str | None:
    """Our licence id for a licence text, or None when nothing licence-like was recognised."""
    if not text or not text.strip():
        return None
    m = _SPDX_LINE.search(text)
    if m and m.group(1).lower() in _SPDX:
        return _SPDX[m.group(1).lower()]
    t = _norm(text[:120_000])
    if "gnu affero general public license" in t:
        return "AGPL-3.0"
    if "gnu lesser general public license" in t or "gnu library general public license" in t:
        version = _gnu_version(t, r"gnu (?:lesser|library) general public license")
        return "LGPL-3.0" if version and version.startswith("3") else "LGPL-2.1"
    if "gnu general public license" in t:
        version = _gnu_version(t, r"gnu general public license")
        if version and version.startswith("2"):
            return "GPL-2.0"
        return "GPL-3.0"
    if "apache license" in t and ("version 2.0" in t or "apache-2.0" in t or "apache 2.0" in t):
        return "Apache-2.0"
    if "mozilla public license" in t and ("2.0" in t):
        return "MPL-2.0"
    if "eclipse public license" in t:
        return "EPL-2.0" if re.search(r"(?:v(?:ersion|\.)?\s*|- v )2\.0", t) or "2.0" in t else "EPL-1.0"
    if "boost software license" in t:
        return "BSL-1.0"
    if "this is free and unencumbered software released into the public domain" in t:
        return "Unlicense"
    if "cc0 1.0" in t or ("creative commons" in t and "cc0" in t):
        return "CC0-1.0"
    if "permission is hereby granted, free of charge, to any person obtaining a copy" in t:
        return "MIT"
    if re.search(r"permission to use, copy, modify, and(?:/or)? distribute this software for any purpose with or "
                 r"without fee is hereby granted", t):
        return "ISC"
    if "redistribution and use in source and binary forms" in t:
        if "neither the name" in t or "may be used to endorse or promote products" in t:
            return "BSD-3-Clause"
        return "BSD-2-Clause"
    return None


_README_MENTION = [
    (re.compile(r"(?i)\b(?:licen[cs]ed|released|distributed|available)\s+under\s+(?:the\s+)?(?:terms\s+of\s+the\s+)?"
                r"(mit|apache(?: license)?,? (?:version )?2\.0|gnu (?:affero |lesser )?general public license"
                r"(?: v?\d(?:\.\d)?)?|[al]?gpl-?v?\d(?:\.\d)?|bsd[- ][23]-clause|mozilla public license(?: 2\.0)?|"
                r"mpl-?2\.0|isc|unlicense|cc0)"), 1),
]


def detect_from_readme(readme: str | None) -> str | None:
    """A licence the README says the project uses (weaker evidence than a LICENSE file)."""
    if not readme:
        return None
    m = _SPDX_LINE.search(readme)
    if m and m.group(1).lower() in _SPDX:
        return _SPDX[m.group(1).lower()]
    for pattern, group in _README_MENTION:
        m = pattern.search(readme)
        if not m:
            continue
        phrase = _norm(m.group(group))
        if phrase == "mit":
            return "MIT"
        if phrase.startswith("apache"):
            return "Apache-2.0"
        if "affero" in phrase or phrase.startswith("agpl"):
            return "AGPL-3.0"
        if "lesser" in phrase or phrase.startswith("lgpl"):
            return "LGPL-3.0" if "3" in phrase else "LGPL-2.1"
        if "general public" in phrase or phrase.startswith("gpl"):
            return "GPL-2.0" if re.search(r"\b2(\.0)?\b", phrase) else "GPL-3.0"
        if phrase.startswith("bsd"):
            return "BSD-3-Clause" if "3" in phrase else "BSD-2-Clause"
        if phrase.startswith(("mozilla", "mpl")):
            return "MPL-2.0"
        if phrase == "isc":
            return "ISC"
        if phrase == "unlicense":
            return "Unlicense"
        if phrase == "cc0":
            return "CC0-1.0"
    return None


def _t(term_id: str, text: str, plain: str) -> dict[str, str]:
    return {"id": term_id, "text": text, "plain": plain}


_NO_WARRANTY = ("The code is provided \"as is\", without any warranty, and its authors are not liable for "
                "any damage it causes.", "If it breaks something, that is on you, not on the authors.")

#: obligations per licence (one checkbox each)
_OBLIGATIONS: dict[str, list[dict[str, str]]] = {
    "MIT": [
        _t("mit-notice", "Keep the copyright notice and the MIT licence text in every copy or substantial portion "
           "of the code.", "If you reuse it, leave the author's name and the licence in."),
        _t("mit-warranty", *_NO_WARRANTY),
    ],
    "ISC": [
        _t("isc-notice", "Keep the copyright notice and the ISC permission notice in all copies.",
           "Leave the author's name and the licence in any copy."),
        _t("isc-warranty", *_NO_WARRANTY),
    ],
    "Apache-2.0": [
        _t("apache-notice", "Keep the licence, copyright, patent, trademark and attribution notices (including the "
           "NOTICE file, if any) in every copy you distribute.", "Ship the licence and the NOTICE file with it."),
        _t("apache-changes", "Mark every file you modify with a prominent notice saying that you changed it.",
           "Say clearly which files you changed."),
        _t("apache-patent", "If you start patent litigation claiming the work infringes a patent, your patent "
           "licence for it ends.", "Sue over patents in it and you lose the right to use those patents."),
        _t("apache-trademark", "The licence does not grant rights to use the project's names, logos or trademarks.",
           "You may use the code, not the project's brand."),
        _t("apache-warranty", *_NO_WARRANTY),
    ],
    "BSD-2-Clause": [
        _t("bsd-notice", "Keep the copyright notice, the conditions and the disclaimer in source code and in the "
           "documentation of binary distributions.", "Keep the licence text with source and binaries."),
        _t("bsd-warranty", *_NO_WARRANTY),
    ],
    "BSD-3-Clause": [
        _t("bsd-notice", "Keep the copyright notice, the conditions and the disclaimer in source code and in the "
           "documentation of binary distributions.", "Keep the licence text with source and binaries."),
        _t("bsd-endorse", "Do not use the names of the copyright holder or contributors to endorse or promote "
           "products derived from the code without written permission.", "Don't advertise with the authors' names."),
        _t("bsd-warranty", *_NO_WARRANTY),
    ],
    "GPL-2.0": [
        _t("gpl-copyleft", "If you distribute this code or software built from it, you must license the whole "
           "work under the GPL v2 and provide (or offer) its complete source code.",
           "Share it, and you must share all of your source under the same licence."),
        _t("gpl-notice", "Keep the copyright notices and the licence text, and give recipients a copy of the GPL.",
           "Keep the licence and the authors' names in."),
        _t("gpl-warranty", *_NO_WARRANTY),
    ],
    "GPL-3.0": [
        _t("gpl-copyleft", "If you distribute this code or software built from it, you must license the whole "
           "work under the GPL v3 and provide its complete corresponding source code.",
           "Share it, and you must share all of your source under the same licence."),
        _t("gpl-notice", "Keep the copyright notices and the licence text, and state your modifications.",
           "Keep the licence and the authors' names in, and say what you changed."),
        _t("gpl-patent", "Contributors grant a patent licence; you may not impose further restrictions (including "
           "patent claims) on recipients.", "You can't use patents to stop others using the code."),
        _t("gpl-warranty", *_NO_WARRANTY),
    ],
    "AGPL-3.0": [
        _t("agpl-copyleft", "If you distribute this code or software built from it, you must license the whole "
           "work under the AGPL v3 and provide its complete source code.",
           "Share it, and you must share all of your source under the same licence."),
        _t("agpl-network", "If users interact with a modified version over a network (e.g. a web service), you "
           "must offer them the complete source code of your version.",
           "Running a changed version as an online service also obliges you to publish your source."),
        _t("agpl-notice", "Keep the copyright notices and the licence text, and state your modifications.",
           "Keep the licence and the authors' names in."),
        _t("agpl-warranty", *_NO_WARRANTY),
    ],
    "LGPL-2.1": [
        _t("lgpl-library", "Changes to the library itself must be released under the LGPL; programs that only link "
           "to it may use another licence if users can replace the library.",
           "You can use the library from closed code, but changes to the library must be shared."),
        _t("lgpl-notice", "Keep the copyright notices and provide the LGPL text with distributions.",
           "Keep the licence with it."),
        _t("lgpl-warranty", *_NO_WARRANTY),
    ],
    "LGPL-3.0": [
        _t("lgpl-library", "Changes to the library itself must be released under the LGPL; programs that only link "
           "to it may use another licence if users can replace the library.",
           "You can use the library from closed code, but changes to the library must be shared."),
        _t("lgpl-notice", "Keep the copyright notices and provide the LGPL and GPL texts with distributions.",
           "Keep the licence with it."),
        _t("lgpl-warranty", *_NO_WARRANTY),
    ],
    "MPL-2.0": [
        _t("mpl-file-copyleft", "Files covered by the MPL that you modify stay under the MPL, and their source must "
           "be available when you distribute them (your own separate files may use another licence).",
           "Changes to MPL files must be shared; your own new files can stay yours."),
        _t("mpl-notice", "Keep the licence notices in the covered files.", "Leave the licence headers in."),
        _t("mpl-warranty", *_NO_WARRANTY),
    ],
    "EPL-1.0": [
        _t("epl-copyleft", "If you distribute modified EPL code, its source code must be available under the EPL.",
           "Changes to the EPL code must be shared when you distribute them."),
        _t("epl-patent", "Contributors grant a patent licence that ends if you sue over patents in the program.",
           "Sue over patents in it and you lose the patent licence."),
        _t("epl-warranty", *_NO_WARRANTY),
    ],
    "EPL-2.0": [
        _t("epl-copyleft", "If you distribute modified EPL code, its source code must be available under the EPL "
           "(or a compatible secondary licence if the project names one).",
           "Changes to the EPL code must be shared when you distribute them."),
        _t("epl-patent", "Contributors grant a patent licence that ends if you sue over patents in the program.",
           "Sue over patents in it and you lose the patent licence."),
        _t("epl-warranty", *_NO_WARRANTY),
    ],
    "BSL-1.0": [
        _t("bsl-notice", "Keep the licence text in copies of the source code (not required for compiled binaries).",
           "Keep the licence with the source code."),
        _t("bsl-warranty", *_NO_WARRANTY),
    ],
    "Unlicense": [
        _t("public-domain", "The authors dedicated the code to the public domain; there are no conditions, but "
           "also no warranty or liability.", "Use it freely - but nobody stands behind it."),
    ],
    "CC0-1.0": [
        _t("public-domain", "The authors waived their copyright (CC0); trademark and patent rights are NOT "
           "granted, and there is no warranty.", "Use it freely, but not the authors' brand or patents."),
    ],
    "unknown": [
        _t("unknown-read", "The licence could not be recognised automatically: I have read the full licence text "
           "myself and will follow it.", "Read the licence yourself - the app could not summarise it."),
    ],
    "none": [
        _t("no-license", "There is no licence, so all rights are reserved by the author: I will only read and "
           "evaluate the code and will not copy, modify or redistribute it without the author's permission.",
           "No licence means you may look, but not reuse or share, without asking the author."),
    ],
}


def name_of(license_id: str) -> str:
    if " OR " in license_id or "," in license_id:
        return "Multiple licences: " + ", ".join(LICENSES.get(i.strip(), {"name": i})["name"]
                                                for i in re.split(r",| OR ", license_id) if i.strip())
    return LICENSES.get(license_id, {"name": license_id})["name"]


def terms_for(license_ids: list[str], *, has_readme: bool, readme_only: bool = False) -> list[dict[str, str]]:
    """Every term the user must tick before an import (licence obligations first, then general terms)."""
    terms: list[dict[str, str]] = []
    seen: set[str] = set()
    for lic in license_ids or ["none"]:
        for term in _OBLIGATIONS.get(lic, _OBLIGATIONS["unknown"]):
            if term["id"] not in seen:
                seen.add(term["id"])
                terms.append(dict(term))
    if readme_only:
        terms.insert(0, _t("license-unconfirmed", "There is no LICENSE file: the licence was taken from the README "
                           "only. I will confirm the terms with the author before relying on them.",
                           "Only the README mentions a licence - check it with the author before reuse."))
    if has_readme:
        terms.append(_t("readme-terms", "I have read the README and will respect any usage terms, restrictions or "
                        "attribution requests it states.", "Follow whatever the README asks for."))
    else:
        terms.append(_t("readme-terms", "There is no README: I will look up the project's usage terms elsewhere "
                        "before using the code.", "Check the project's terms yourself - there is no README."))
    terms.append(_t("unsafe-code", "Cloned code may contain bugs, vulnerabilities or malicious logic even after a "
                    "virus scan: I will review it before running it.", "A clean virus scan does not make code safe."))
    terms.append(_t("my-responsibility", "I am responsible for complying with the licence and with the terms of the "
                    "site hosting the repository; these summaries are not legal advice.",
                    "You - not Elvin Ace - are responsible for using it legally."))
    return terms


def summarize(license_text: str | None, readme: str | None, extra_texts: list[str] | None = None
              ) -> dict[str, Any]:
    """Detect the licence(s) from LICENSE/COPYING files (or the README) and build the terms."""
    found: list[str] = []
    for text in [license_text or "", *(extra_texts or [])]:
        lic = detect(text) if text.strip() else None
        if text.strip() and lic is None:
            lic = "unknown"
        if lic and lic not in found:
            found.append(lic)
    readme_only = False
    if not found:
        lic = detect_from_readme(readme)
        if lic:
            found, readme_only = [lic], True
    ids = found or ["none"]
    license_id = " OR ".join(ids) if len(ids) > 1 else ids[0]
    return {"license_id": license_id[:40], "license_name": name_of(license_id)[:120],
            "terms": terms_for(ids, has_readme=bool((readme or "").strip()), readme_only=readme_only),
            "readme_only": readme_only, "ids": ids}

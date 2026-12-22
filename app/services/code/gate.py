"""Library gate: every dependency the agent wants to use is checked before any code is written or installed.

Verdicts per dependency:

* ``go``        exists on its registry and has no known advisory for the requested/latest version;
* ``upgrade``   vulnerable, but a fixed version exists -> the agent must use (and the gate pins) that safe version;
* ``blocked``   invented / non-existent (AI hallucination), known-malicious (OSV ``MAL-``), a typo of a popular
                package (typosquatting risk), a direct URL/VCS/custom-index source, or vulnerable without a fix -
                always with an alternative when one is known;
* ``builtin``   part of the language (Python stdlib / Node built-ins) - nothing to install;
* ``unverified`` OSV.dev or the registry could not be reached - shown as a warning and never installed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shlex
import sys
import tomllib
from dataclasses import asdict, dataclass, field
from typing import Any

from app.services.code import osv

POPULAR: dict[str, set[str]] = {
    "PyPI": {
        "requests", "numpy", "pandas", "flask", "django", "fastapi", "pydantic", "sqlalchemy", "pytest", "boto3",
        "botocore", "urllib3", "setuptools", "six", "python-dateutil", "pyyaml", "jinja2", "click", "matplotlib",
        "scipy", "scikit-learn", "pillow", "beautifulsoup4", "lxml", "cryptography", "httpx", "aiohttp", "uvicorn",
        "gunicorn", "celery", "redis", "psycopg2", "psycopg2-binary", "psycopg", "pymongo", "tensorflow", "torch",
        "transformers", "keras", "opencv-python", "selenium", "playwright", "openai", "anthropic", "tqdm", "rich",
        "typer", "attrs", "certifi", "idna", "charset-normalizer", "packaging", "wheel", "pip", "websockets",
        "werkzeug", "markupsafe", "itsdangerous", "alembic", "marshmallow", "pyjwt", "bcrypt", "paramiko",
        "docker", "colorama", "tabulate", "openpyxl", "xlrd", "pytz", "tzdata", "sympy", "networkx", "seaborn",
        "plotly", "dash", "streamlit", "gradio", "langchain", "nltk", "spacy", "regex", "simplejson", "ujson",
        "orjson", "protobuf", "grpcio", "coverage", "mypy", "black", "ruff", "flake8", "pylint", "isort", "tox",
        "jsonschema", "toml", "tomli", "pyopenssl", "asyncpg", "aiofiles", "starlette", "python-multipart",
        "python-dotenv", "loguru", "sentry-sdk", "prometheus-client", "pyarrow", "polars", "dask", "numba",
        "statsmodels", "xgboost", "lightgbm", "pytest-asyncio", "pytest-cov", "faker", "factory-boy", "arrow",
        "pendulum", "pymysql", "mysqlclient", "aiosqlite", "httpcore", "anyio", "sniffio", "h11", "pyserial",
        "pycryptodome", "argon2-cffi", "passlib", "python-jose", "authlib", "boto", "google-cloud-storage",
    },
    "npm": {
        "react", "react-dom", "vue", "express", "lodash", "axios", "moment", "dayjs", "chalk", "commander",
        "debug", "uuid", "dotenv", "jest", "mocha", "chai", "typescript", "webpack", "vite", "eslint", "prettier",
        "next", "nuxt", "svelte", "jquery", "underscore", "async", "body-parser", "cors", "mongoose", "mysql",
        "mysql2", "pg", "sequelize", "redis", "socket.io", "ws", "yargs", "minimist", "glob", "rimraf", "fs-extra",
        "node-fetch", "cross-env", "nodemon", "ts-node", "tailwindcss", "postcss", "autoprefixer", "sass",
        "bootstrap", "rxjs", "zod", "joi", "bcrypt", "bcryptjs", "jsonwebtoken", "passport", "helmet", "morgan",
        "winston", "pino", "cheerio", "puppeteer", "playwright", "three", "d3", "chart.js", "classnames",
        "prop-types", "redux", "react-redux", "react-router", "react-router-dom", "styled-components", "graphql",
        "firebase", "aws-sdk", "stripe", "nodemailer", "multer", "sharp", "vitest", "cypress", "electron",
        "supertest", "knex", "prisma", "@prisma/client", "koa", "hapi", "fastify", "nestjs", "esbuild", "rollup",
        "parcel", "babel-loader", "ts-jest", "concurrently", "date-fns", "immer", "zustand", "swr", "formik",
    },
}

#: well-known wrong / dangerous names -> what to use instead
ALTERNATIVES: dict[str, dict[str, str]] = {
    "PyPI": {
        "pycrypto": "pycryptodome (pycrypto is unmaintained and vulnerable)",
        "crypto": "pycryptodome", "cv2": "opencv-python", "pil": "pillow", "yaml": "pyyaml",
        "sklearn": "scikit-learn", "dateutil": "python-dateutil", "dotenv": "python-dotenv",
        "bs4": "beautifulsoup4", "jwt": "pyjwt", "serial": "pyserial", "telegram": "python-telegram-bot",
        "python-jose": "pyjwt or authlib", "mysql-python": "mysqlclient or pymysql", "nose": "pytest",
        "distutils": "setuptools", "pyopenssl": "cryptography", "md5": "hashlib (standard library)",
    },
    "npm": {
        "request": "axios or the built-in fetch (request is deprecated)", "node-uuid": "uuid",
        "colors": "chalk (colors shipped sabotaged versions)", "faker": "@faker-js/faker (faker was sabotaged)",
        "left-pad": "String.prototype.padStart", "querystring": "URLSearchParams (built in)",
        "node-sass": "sass", "tslint": "eslint", "request-promise": "axios",
        "crypto": "the built-in node:crypto module", "fs": "the built-in node:fs module",
        "http": "the built-in node:http module", "path": "the built-in node:path module",
    },
}

#: always refused (deprecated, abandoned or sabotaged in the past) - the alternative is suggested instead
DENYLIST: dict[str, set[str]] = {
    "PyPI": {"pycrypto", "nose", "mysql-python"},
    "npm": {"request", "request-promise", "node-uuid", "faker", "node-sass", "tslint", "left-pad"},
}

NODE_BUILTINS = {"assert", "buffer", "child_process", "cluster", "console", "constants", "crypto", "dgram",
                 "dns", "domain", "events", "fs", "http", "http2", "https", "inspector", "module", "net", "os",
                 "path", "perf_hooks", "process", "punycode", "querystring", "readline", "repl", "stream",
                 "string_decoder", "sys", "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm",
                 "wasi", "worker_threads", "zlib", "test"}


@dataclass
class Dep:
    ecosystem: str  # PyPI | npm | ...
    name: str
    version: str | None = None  # exact version when pinned
    source: str = "plan"  # plan | <manifest path> | command
    spec: str = ""  # the original requirement text

    def key(self) -> tuple[str, str]:
        return (self.ecosystem, osv.normalize_name(self.ecosystem, self.name))


@dataclass
class Verdict:
    ecosystem: str
    name: str
    version: str | None
    status: str  # go | upgrade | blocked | builtin | unverified
    reason: str = ""
    safe_version: str | None = None
    alternative: str | None = None
    source: str = "plan"
    advisories: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"


def _distance(a: str, b: str) -> int:
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def typo_of(ecosystem: str, name: str) -> str | None:
    """The popular package ``name`` looks like a typo of (typosquatting risk), if any."""
    norm = osv.normalize_name(ecosystem, name)
    popular = {osv.normalize_name(ecosystem, p) for p in POPULAR.get(ecosystem, set())}
    if norm in popular or len(norm) < 4:
        return None
    for candidate in sorted(popular):
        limit = 1 if len(candidate) < 8 else 2
        if _distance(norm, candidate) <= limit and norm.replace("-", "") != candidate.replace("-", ""):
            return candidate
    return None


def _builtin(dep: Dep) -> bool:
    """Part of the language itself (Python standard library / Node built-in module)."""
    if dep.ecosystem == "PyPI":
        return dep.name.lower() in sys.stdlib_module_names
    if dep.ecosystem == "npm":
        return dep.name.removeprefix("node:") in NODE_BUILTINS
    return False


async def check_one(dep: Dep) -> Verdict:
    eco = osv.ecosystem_name(dep.ecosystem)
    name = dep.name.strip()
    alt = ALTERNATIVES.get(eco, {}).get(osv.normalize_name(eco, name))
    base = {"ecosystem": eco, "name": name, "version": dep.version, "source": dep.source}
    if _builtin(Dep(eco, name)):
        if dep.source == "plan" or name.startswith("node:"):
            return Verdict(**base, status="builtin", reason="part of the standard library - nothing to install")
        # installing a package named like a built-in module gets an old backport or a placeholder/squat
        return Verdict(**base, status="blocked", alternative=alt or f"the built-in '{name}' module",
                       reason=f"'{name}' is part of the language - do not install a package with that name")
    if osv.normalize_name(eco, name) in DENYLIST.get(eco, set()):
        return Verdict(**base, status="blocked", alternative=alt or "a maintained alternative",
                       reason=f"'{name}' is deprecated, abandoned or was sabotaged - not allowed")
    if dep.spec and re.search(r"(?i)(git\+|https?://|file:|--(extra-)?index-url|^-i\s)", dep.spec):
        return Verdict(**base, status="blocked", reason="direct URL / VCS / custom index sources cannot be verified",
                       alternative=f"the registry release of {name}")
    try:
        info = await osv.registry_info(eco, name)
    except osv.LookupFailed as exc:
        return Verdict(**base, status="unverified", reason=str(exc), alternative=alt)
    if not info.exists:
        typo = typo_of(eco, name)
        return Verdict(**base, status="blocked", alternative=alt or typo,
                       reason=f"'{name}' does not exist on {eco} (invented or misspelled package name)")
    typo = typo_of(eco, name)
    if typo and not alt:
        return Verdict(**base, status="blocked", alternative=typo,
                       reason=f"'{name}' looks like a misspelling of the popular package '{typo}' (typosquatting)")
    version = dep.version
    if version and info.versions and version not in info.versions:
        return Verdict(**base, status="upgrade", safe_version=info.latest, alternative=alt,
                       reason=f"version {version} was never published; latest is {info.latest}")
    check_version = version or info.latest
    try:
        vulns = await osv.query(eco, name, check_version) if check_version else await osv.query(eco, name)
    except osv.LookupFailed as exc:
        return Verdict(**base, status="unverified", reason=str(exc), alternative=alt)
    if osv.is_malicious(vulns):
        return Verdict(**base, status="blocked", reason="known-malicious package (OSV malicious-packages database)",
                       alternative=alt or "a well-known, maintained package for the same job",
                       advisories=[osv.advisory_summary(v) for v in vulns[:10]])
    if vulns:
        all_vulns = vulns
        with contextlib.suppress(osv.LookupFailed):
            all_vulns = await osv.query(eco, name)  # every advisory, to pick a version none of them affects
        safe = osv.smallest_fix(all_vulns, eco, name, check_version, info.versions or None)
        advisories = [osv.advisory_summary(v) for v in vulns[:10]]
        if safe:
            return Verdict(**base, status="upgrade", safe_version=safe, advisories=advisories, alternative=alt,
                           reason=f"{len(vulns)} known vulnerabilit{'y' if len(vulns) == 1 else 'ies'} in "
                                  f"{check_version}; {safe} fixes {'it' if len(vulns) == 1 else 'all of them'}")
        return Verdict(**base, status="blocked", advisories=advisories,
                       alternative=alt or "a maintained alternative without known vulnerabilities",
                       reason=f"vulnerable ({len(vulns)} advisories) and no fixed release exists")
    note = f" (deprecated: {info.deprecated})" if info.deprecated else ""
    return Verdict(**base, status="go", safe_version=None if version else info.latest, alternative=alt,
                   reason=f"no known advisories for {check_version or 'the latest version'}{note}")


async def check(deps: list[Dep]) -> list[Verdict]:
    """Check every dependency (deduplicated, at most 200 per call, 6 at a time)."""
    unique: dict[tuple[str, str, str], Dep] = {}
    for dep in deps:
        if not dep.name:
            continue
        unique.setdefault((*dep.key(), dep.version or ""), dep)
    items = list(unique.values())[:200]
    sem = asyncio.Semaphore(6)

    async def one(d: Dep) -> Verdict:
        async with sem:
            return await check_one(d)

    return list(await asyncio.gather(*(one(d) for d in items)))


# ------------------------------------------------------------------ dependency extraction
_REQ_LINE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*(?:(===|==|>=|<=|~=|!=|>|<)\s*"
                       r"([A-Za-z0-9.*+!_-]+))?")


def parse_requirement(line: str, source: str) -> Dep | None:
    raw = line.split("#", 1)[0].strip() if not line.lstrip().startswith(("git+", "http")) else line.strip()
    if not raw:
        return None
    if raw.startswith(("-r", "-c", "--requirement", "--constraint")):
        return None
    if re.match(r"^(-e|--editable)\s+", raw) and not re.search(r"(?i)(git\+|https?://)", raw):
        return None  # editable install of a local folder (the project itself)
    if re.match(r"(?i)^(--(extra-)?index-url|-i\s|--find-links|-f\s|--trusted-host)", raw):
        return Dep("PyPI", "custom-index", None, source, raw)
    if re.search(r"(?i)(git\+|https?://|file:|^-e\s)", raw):
        name = re.sub(r"(?i).*(?:#egg=|/)([A-Za-z0-9._-]+?)(?:\.git)?$", r"\1", raw)[:80] or raw[:80]
        return Dep("PyPI", name, None, source, raw)
    if raw.startswith("-"):
        return None
    m = _REQ_LINE.match(raw.split(";", 1)[0])
    if not m:
        return None
    name, _extras, op, ver = m.groups()
    exact = ver if op in ("==", "===") and ver and "*" not in ver else None
    return Dep("PyPI", name, exact, source, raw)


def deps_from_requirements(text: str, source: str = "requirements.txt") -> list[Dep]:
    out = []
    for line in text.splitlines():
        dep = parse_requirement(line, source)
        if dep:
            out.append(dep)
    return out


def _npm_version(spec: str) -> str | None:
    spec = (spec or "").strip()
    m = re.match(r"^[\^~=v]?\s*(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)$", spec)
    return m.group(1) if m else None


def deps_from_package_json(text: str, source: str = "package.json") -> list[Dep]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    out = []
    for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        for name, spec in (data.get(section) or {}).items():
            spec = str(spec)
            if re.match(r"(?i)^(git|https?|file|link|github):|/", spec):
                out.append(Dep("npm", name, None, source, f"{name}@{spec}"))
                continue
            out.append(Dep("npm", name, _npm_version(spec), source, f"{name}@{spec}"))
    return out


def deps_from_pyproject(text: str, source: str = "pyproject.toml") -> list[Dep]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    out: list[Dep] = []
    project = data.get("project") or {}
    for req in project.get("dependencies") or []:
        dep = parse_requirement(str(req), source)
        if dep:
            out.append(dep)
    for group in (project.get("optional-dependencies") or {}).values():
        for req in group or []:
            dep = parse_requirement(str(req), source)
            if dep:
                out.append(dep)
    poetry = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
    for name, spec in poetry.items():
        if name.lower() == "python":
            continue
        ver = spec if isinstance(spec, str) else (spec or {}).get("version", "")
        exact = ver if re.fullmatch(r"\d+(\.\d+)*", str(ver or "")) else None
        out.append(Dep("PyPI", name, exact, source, f"{name} {ver}"))
    return out


def deps_from_file(path: str, content: str) -> list[Dep]:
    name = path.rsplit("/", 1)[-1].lower()
    if re.fullmatch(r"requirements[\w.-]*\.(txt|in)", name):
        return deps_from_requirements(content, path)
    if name == "package.json":
        return deps_from_package_json(content, path)
    if name == "pyproject.toml":
        return deps_from_pyproject(content, path)
    return []


_PIP = re.compile(r"^(?:python3?(?:\.\d+)?\s+-m\s+)?pip3?\s+install\b")
_NPM = re.compile(r"^(?:npm\s+(?:install|i|add)|yarn\s+add|pnpm\s+(?:add|install|i))\b")


def deps_from_command(command: str) -> list[Dep]:
    """Packages a shell command would install (pip / npm / yarn / pnpm), including chained commands."""
    out: list[Dep] = []
    for part in re.split(r"&&|\|\||;|\|", command):
        part = part.strip()
        try:
            tokens = shlex.split(part)
        except ValueError:
            tokens = part.split()
        joined = " ".join(tokens)
        if _PIP.match(joined):
            idx = tokens.index("install") + 1
            skip_next = False
            for tok in tokens[idx:]:
                if skip_next:
                    skip_next = False
                    continue
                if tok in ("-r", "--requirement", "-c", "--constraint", "-t", "--target", "--prefix"):
                    skip_next = True
                    continue
                if tok in ("-i", "--index-url", "--extra-index-url"):
                    out.append(Dep("PyPI", "custom-index", None, "command", f"{tok} (custom package index)"))
                    skip_next = True
                    continue
                if tok.startswith("-"):
                    continue
                dep = parse_requirement(tok, "command")
                if dep:
                    out.append(dep)
        elif _NPM.match(joined):
            words = [t for t in tokens[2:] if not t.startswith("-")]
            for word in words:
                if re.match(r"(?i)^(git|https?|file|github):", word):
                    out.append(Dep("npm", word[:80], None, "command", word))
                    continue
                if word.startswith("@"):
                    name, _, ver = word[1:].partition("@")
                    name = "@" + name
                else:
                    name, _, ver = word.partition("@")
                out.append(Dep("npm", name, _npm_version(ver) if ver else None, "command", word))
    return out


def installs_packages(command: str) -> bool:
    return any(_PIP.match(" ".join(p.split())) or _NPM.match(" ".join(p.split()))
               for p in re.split(r"&&|\|\||;|\|", command))


# ------------------------------------------------------------------ pinning safe versions
def pin_requirements(text: str, upgrades: dict[str, str]) -> str:
    """Rewrite requirements text so each name in ``upgrades`` is pinned to its safe version."""
    lines = []
    norm = {osv.normalize_name("PyPI", k): v for k, v in upgrades.items()}
    for line in text.splitlines():
        dep = parse_requirement(line, "x")
        if dep and osv.normalize_name("PyPI", dep.name) in norm:
            m = _REQ_LINE.match(line.strip())
            extras = (m.group(2) or "") if m else ""
            marker = (";" + line.split(";", 1)[1]) if ";" in line else ""
            line = f"{dep.name}{extras}=={norm[osv.normalize_name('PyPI', dep.name)]}{marker}"
        lines.append(line)
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def pin_package_json(text: str, upgrades: dict[str, str]) -> str:
    try:
        data = json.loads(text)
    except ValueError:
        return text
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        block = data.get(section) or {}
        for name in list(block):
            if name.lower() in {k.lower() for k in upgrades}:
                safe = next(v for k, v in upgrades.items() if k.lower() == name.lower())
                prefix = str(block[name])[:1] if str(block[name])[:1] in "^~" else ""
                block[name] = f"{prefix}{safe}"
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def pin_command(command: str, upgrades: dict[str, str]) -> str:
    """``pip install flask==0.12`` -> ``pip install flask==<safe>`` for every upgraded package."""
    out = command
    for name, safe in upgrades.items():
        pattern = re.compile(rf"(?<![\w.-]){re.escape(name)}(?:\s*(?:==|>=|~=|@)\s*[\w.*+!-]+)?(?![\w.-])", re.I)
        out = pattern.sub(f"{name}=={safe}" if _PIP.search(out) else f"{name}@{safe}", out)
    return out

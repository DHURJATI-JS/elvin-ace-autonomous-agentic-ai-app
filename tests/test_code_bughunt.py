"""Bug Hunt: every rule category on fixtures (+ negatives), chunking / AI-answer validation, merge + dedupe,
CSV export (formula-injection safe), the API flow through the queue with a fake LLM, the LLM-unavailable path,
folder traversal, pruning, the code.bug_hunt tool, auth and CSRF."""

from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import shutil
import uuid

import pytest

from app.services.code import bughunt
from app.services.code import limits as L
from tests.conftest import api_headers, drain_jobs

POSITIVE = [
    ("a.py", "x = eval(user_input)\n", "py-eval"),
    ("a.py", "exec(code)\n", "py-exec"),
    ("a.js", "eval(x);\n", "js-eval"),
    ("a.js", "const f = new Function('return 1');\n", "js-new-function"),
    ("a.js", 'setTimeout("alert(1)", 10);\n', "js-string-timer"),
    ("a.php", "<?php eval($code); ?>\n", "php-eval"),
    ("a.py", "cursor.execute(\"SELECT * FROM users WHERE name = '\" + name + \"'\")\n", "sql-concat"),
    ("a.py", 'cursor.execute(f"SELECT * FROM t WHERE id = {uid}")\n', "py-sql-fstring"),
    ("a.py", 'cur.execute("DELETE FROM t WHERE id = %s" % uid)\n', "sql-concat"),
    ("a.py", 'cur.execute("UPDATE users SET name = \'{}\'".format(n))\n', "sql-concat"),
    ("a.js", "db.query(`SELECT * FROM users WHERE id = ${req.params.id}`);\n", "js-sql-template"),
    ("a.js", 'db.query("SELECT * FROM users WHERE id = " + req.params.id);\n', "sql-concat"),
    ("a.php", '$r = mysqli_query($c, "SELECT * FROM users WHERE id = " . $_GET["id"]);\n', "sql-concat"),
    ("a.py", "subprocess.run(cmd, shell=True)\n", "py-shell-true"),
    ("a.py", 'os.system("rm -rf " + path)\n', "py-os-system"),
    ("a.py", "out = os.popen(cmd).read()\n", "py-os-system"),
    ("a.js", 'child_process.exec("ls " + dir);\n', "js-child-exec"),
    ("a.js", "execSync(cmd);\n", "js-child-exec"),
    ("a.js", "spawn(cmd, args, { shell: true });\n", "js-spawn-shell"),
    ("a.php", "system('ping ' . $host);\n", "php-system"),
    ("a.py", "h = hashlib.md5(password.encode()).hexdigest()\n", "py-weak-hash"),
    ("a.js", "crypto.createHash('sha1').update(token);\n", "js-weak-hash"),
    ("A.java", 'MessageDigest md = MessageDigest.getInstance("MD5");\n', "java-weak-hash"),
    ("a.php", "$h = md5($password);\n", "php-weak-hash"),
    ("a.py", "c = DES.new(key, DES.MODE_CBC, iv)\n", "weak-cipher"),
    ("a.js", "crypto.createCipheriv('des-ede3-cbc', key, iv);\n", "weak-cipher"),
    ("a.py", "c = AES.new(key, AES.MODE_ECB)\n", "ecb-mode"),
    ("a.py", "token = ''.join(random.choice(chars) for _ in range(32))\n", "py-insecure-random"),
    ("a.js", "const token = Math.random().toString(36).slice(2);\n", "js-insecure-random"),
    ("a.py", 'f = open(request.args.get("file"))\n', "py-path-traversal"),
    ("a.py", 'return send_file(request.args["path"])\n', "py-path-traversal"),
    ("a.js", "res.sendFile(path.join(__dirname, req.params.name));\n", "js-path-traversal"),
    ("a.js", "fs.readFile(req.query.file, cb);\n", "js-path-traversal"),
    ("a.php", "include($_GET['page']);\n", "php-include"),
    ("a.py", "obj = pickle.loads(data)\n", "py-pickle"),
    ("a.py", "cfg = yaml.load(text)\n", "py-yaml-load"),
    ("a.php", "$o = unserialize($_COOKIE['x']);\n", "php-unserialize"),
    ("a.js", "const obj = serialize.unserialize(req.body.data);\n", "js-unserialize"),
    ("a.py", "requests.get(url, verify=False)\n", "py-tls-off"),
    ("a.py", "ctx = ssl._create_unverified_context()\n", "py-tls-off"),
    ("a.js", "new https.Agent({ rejectUnauthorized: false });\n", "js-tls-off"),
    (".env", "NODE_TLS_REJECT_UNAUTHORIZED=0\n", "env-tls-off"),
    ("main.go", "tls.Config{InsecureSkipVerify: true}\n", "go-tls-off"),
    ("a.py", "app.run(debug=True)\n", "py-debug"),
    ("settings.py", "DEBUG = True\n", "py-debug"),
    ("config.yml", "DEBUG: true\n", "env-debug"),
    ("a.js", "el.innerHTML = userText;\n", "js-innerhtml"),
    ("a.js", "el.insertAdjacentHTML('beforeend', html);\n", "js-html-sink"),
    ("a.js", "document.write(x);\n", "js-html-sink"),
    ("a.jsx", "<div dangerouslySetInnerHTML={{__html: x}} />\n", "react-dangerous-html"),
    ("t.html", "<p>{{ comment | safe }}</p>\n", "tpl-unescaped"),
    ("t.vue", '<div v-html="raw"></div>\n', "tpl-unescaped"),
    ("a.py", 'html = Markup(f"<b>{name}</b>")\n', "py-markup"),
    ("a.py", "env = Environment(autoescape=False)\n", "py-autoescape-off"),
    ("a.py", 'app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True)\n', "cors-credentials"),
    ("a.js", 'app.use(cors({ origin: "*", credentials: true }));\n', "cors-credentials"),
    ("a.py", 'app.add_middleware(CORSMiddleware, allow_origins=["*"])\n', "cors-wildcard"),
    ("a.py", 'jwt.decode(token, options={"verify_signature": False})\n', "py-jwt-noverify"),
    ("a.py", 'jwt.decode(token, key, algorithms=["none"])\n', "jwt-alg-none"),
    ("a.js", "const claims = jwt.decode(t);\n", "js-jwt-decode"),
    ("a.py", "t = tempfile.mktemp()\n", "py-mktemp"),
    ("a.py", 'app.run(host="0.0.0.0")\n', "bind-all-interfaces"),
    ("a.py", 'AWS = "AKIAABCDEFGHIJKLMNOP"\n', "secret:aws-access-key"),
    ("a.py", 'password = "hunter2hunter2"\n', "secret:hardcoded-password"),
    ("a.js", 'const gh = "ghp_' + "a" * 36 + '";\n', "secret:github-token"),
    (".env", "X=1\n", "secret:file"),
    ("keys/server.pem", "not really a key\n", "secret:file"),
]

NEGATIVE = [
    ("a.py", "x = ast.literal_eval(s)\n", "py-eval"),
    ("a.py", "# eval(commented_out)\n", "py-eval"),
    ("a.js", "// eval(commented)\n", "js-eval"),
    ("a.py", 'cursor.execute("SELECT * FROM users WHERE id = %s", (uid,))\n', "sql-concat"),
    ("a.py", 'msg = f"Please select a file from {folder}"\n', "py-sql-fstring"),
    ("a.py", 'log("Deleted from table " + name)\n', "sql-concat"),
    ("a.js", "const q = sql`SELECT * FROM users WHERE id = ${id}`;\n", "js-sql-template"),
    ("a.js", "const m = /a/.exec(str);\n", "js-child-exec"),
    ("a.py", "h = hashlib.md5(data, usedforsecurity=False)\n", "py-weak-hash"),
    ("a.py", "roll = random.randint(1, 6)\n", "py-insecure-random"),
    ("a.py", "cfg = yaml.load(text, Loader=yaml.SafeLoader)\n", "py-yaml-load"),
    ("a.py", "cfg = yaml.safe_load(text)\n", "py-yaml-load"),
    ("a.py", 'return send_from_directory(folder, secure_filename(request.args["f"]))\n', "py-path-traversal"),
    ("a.js", 'el.innerHTML = "";\n', "js-innerhtml"),
    ("a.js", "setTimeout(() => go(), 10);\n", "js-string-timer"),
    ("a.py", 'app.add_middleware(CORSMiddleware, allow_origins=["*"])\n', "cors-credentials"),
    ("a.py", 'password = os.environ["DB_PASSWORD"]\n', "secret:hardcoded-password"),
    ("a.py", 'api_key = "your_api_key_here"\n', "secret:hardcoded-password"),
    ("a.py", 'password = "changeme"\n', "secret:hardcoded-password"),
    (".env.example", "API_KEY=\n", "secret:file"),
    ("dist/app.min.js", "eval(x);" + "a" * 3000 + "\n", "js-eval"),
    ("README.md", "Run `eval(x)` and app.run(debug=True)\n", "py-eval"),
    ("notes.txt", "subprocess.run(cmd, shell=True)\n", "py-shell-true"),
]


def _rules(path: str, code: str) -> set[str]:
    return {f["rule"] for f in bughunt.scan_text(path, code)}


@pytest.mark.parametrize(("path", "code", "rule"), POSITIVE)
def test_rule_hits(path, code, rule):
    assert rule in _rules(path, code), bughunt.scan_text(path, code)


@pytest.mark.parametrize(("path", "code", "rule"), NEGATIVE)
def test_rule_negatives(path, code, rule):
    assert rule not in _rules(path, code), bughunt.scan_text(path, code)


def test_every_rule_category_is_covered_by_fixtures():
    hit_rules = {rule for _p, _c, rule in POSITIVE}
    assert {r.id for r in bughunt.RULES} <= hit_rules


def test_severity_depends_on_context_and_secrets_are_masked():
    def sev(path, code, rule):
        return next(f["severity"] for f in bughunt.scan_text(path, code) if f["rule"] == rule)

    assert sev("a.py", 'os.system("ls -la")\n', "py-os-system") == "low"
    assert sev("a.py", "os.system(cmd)\n", "py-os-system") == "high"
    assert sev("a.py", "etag = hashlib.md5(body).hexdigest()\n", "py-weak-hash") == "low"
    assert sev("a.py", "h = hashlib.md5(password).hexdigest()\n", "py-weak-hash") == "high"
    assert not _rules("a.py", 'cur.execute("SELECT * FROM t WHERE k = \'" + "constant" + "\'")\n') & {"sql-concat"}
    leaky = 'cur.execute("SELECT * FROM t WHERE k = \'AKIAABCDEFGHIJKLMNOP\' AND id = " + uid)\n'
    findings = bughunt.scan_text("a.py", leaky)
    sql = next(f for f in findings if f["rule"] == "sql-concat")
    assert "AKIAABCDEFGHIJKLMNOP" not in sql["excerpt"]
    secret = next(f for f in findings if f["rule"] == "secret:aws-access-key")
    assert "AKIAABCDEFGHIJKLMNOP" not in secret["excerpt"] and secret["cwe"] == "CWE-798"


def test_rule_scan_skips_binary_lockfiles_vendor_and_huge(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("eval(x)\n", encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    (tmp_path / "blob.dat2").write_bytes(b"\x00\x01binary\x00")
    (tmp_path / "package-lock.json").write_text('{"x": "eval(x)"}', encoding="utf-8")
    (tmp_path / "node_modules" / "lib").mkdir(parents=True)
    (tmp_path / "node_modules" / "lib" / "index.js").write_text("eval(x);\n", encoding="utf-8")
    (tmp_path / "big.py").write_text("eval(x)\n" * 200_000, encoding="utf-8")
    result = bughunt.rule_scan(tmp_path)
    assert result.files_scanned == 1 and result.skipped == 1
    assert {f["file"] for f in result.findings} == {"src/app.py"}
    only_src = bughunt.rule_scan(tmp_path, "src")
    assert only_src.files_scanned == 1 and [p for p, _ in only_src.sources] == ["src/app.py"]


def test_chunks_split_big_files_with_line_ranges():
    big = "\n".join(f"line_{n} = {n}" for n in range(1, 801))
    chunks = bughunt.build_chunks([("small.py", "a = 1\nb = 2\n"), ("big.py", big)], 2000)
    assert len(chunks) > 3
    assert all(len(c["text"]) <= 2100 for c in chunks)
    assert chunks[0]["files"]["small.py"] == [1, 2]
    covered = sorted({n for c in chunks if "big.py" in c["files"]
                      for n in range(c["files"]["big.py"][0], c["files"]["big.py"][1] + 1)})
    assert covered == list(range(1, 801))
    assert "1| line_1 = 1" in chunks[0]["text"] or "1| line_1 = 1" in chunks[1]["text"]


def test_ai_answers_are_validated():
    chunk = {"text": "", "files": {"src/app.py": [1, 10], "web/x.js": [1, 3]}}
    texts = {"src/app.py": [f"line {n}" for n in range(1, 11)], "web/x.js": ["a", "b", "c"]}
    items = [
        {"file": "src/app.py", "line": 4, "severity": "MODERATE", "title": "SQLi", "description": "d", "fix": "f"},
        {"file": "app.py", "line": "line 7", "severity": "crit", "title": "basename maps", "description": ""},
        {"file": "other.py", "line": 1, "severity": "high", "title": "not in chunk"},
        {"file": "web/x.js", "line": 99, "severity": "weird", "title": "line out of range"},
        {"file": "src/app.py", "line": 2, "title": ""},
        "garbage",
    ]
    out = bughunt.normalise_ai(items, chunk, texts)
    assert [f["title"] for f in out] == ["SQLi", "basename maps", "line out of range"]
    assert out[0]["severity"] == "medium" and out[0]["excerpt"] == "line 4" and out[0]["source"] == "ai"
    assert out[1]["file"] == "src/app.py" and out[1]["line"] == 7 and out[1]["severity"] == "critical"
    assert out[2]["line"] is None and out[2]["severity"] == "medium"


def test_merge_confirms_dedupes_sorts_and_caps(monkeypatch):
    rule = bughunt.scan_text("app.py", "\n\nos.system(cmd)\n")
    ai = [bughunt._finding(source="ai", title="Command injection", severity="critical", file="app.py", line=3,
                           description="shell command from input", category="cmd"),
          bughunt._finding(source="ai", title="Missing auth", severity="low", file="app.py", line=1, category=""),
          bughunt._finding(source="ai", title="Missing auth", severity="low", file="app.py", line=1, category="")]
    merged = bughunt.merge_findings(rule, ai)
    assert [f["source"] for f in merged] == ["rule+ai", "ai"]
    assert merged[0]["severity"] == "critical" and merged[0]["ai_note"] and merged[0]["id"] == "F1"
    monkeypatch.setattr(L, "BUGHUNT_MAX_FINDINGS", 1)
    assert len(bughunt.merge_findings(rule, ai)) == 1
    assert bughunt.count_findings(merged)["total"] == 2


def test_csv_export_is_formula_injection_safe():
    from app.models.code_models import CodeBugHunt

    hunt = CodeBugHunt(project_id=1, findings=[{
        "id": "F1", "severity": "high", "title": '=HYPERLINK("http://x","y")', "file": "+evil.py", "line": 3,
        "source": "rule", "rule": "py-eval", "cwe": "CWE-95", "description": "-desc", "fix": "@fix",
        "excerpt": "eval(x), \"quoted\"\nnext"}])
    rows = list(csv.reader(io.StringIO(bughunt.to_csv(hunt))))
    assert rows[0] == list(bughunt._CSV_COLUMNS)
    row = dict(zip(rows[0], rows[1], strict=True))
    assert row["title"].startswith("'=") and row["file"].startswith("'+")
    assert row["description"].startswith("'-") and row["fix"].startswith("'@")
    assert row["excerpt"] == 'eval(x), "quoted"\nnext' and row["line"] == "3"


def test_job_is_registered_in_the_background_lane():
    from app.services.queue import handlers

    spec = handlers()["code.bughunt"]
    assert spec.lane == "background" and spec.max_attempts == 1 and spec.timeout_s == 1800


# ------------------------------------------------------------------ API + queue
_WRITTEN: list[str] = []


@pytest.fixture(autouse=True)
def _remove_fixture_files():
    """Fixture code written straight into project folders is removed again, so the next app start's workspace
    integrity check (Files feature) never sees files it did not register."""
    yield
    from app.services.code.paths import project_root

    for slug in _WRITTEN:
        with contextlib.suppress(Exception):
            base = project_root(slug, create=False)
            for child in list(base.iterdir()):
                shutil.rmtree(child) if child.is_dir() else child.unlink()
    _WRITTEN.clear()


def _project(client) -> dict:
    # The workspace integrity gate (Files feature) may still be locked by files another test module left behind;
    # it is not what these tests are about.
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False
    r = client.post("/api/projects", json={"name": f"Bughunt {uuid.uuid4().hex[:8]}"}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def _write(slug: str, files: dict[str, str]) -> None:
    from app.services.code.paths import project_root

    _WRITTEN.append(slug)
    base = project_root(slug)
    for rel, text in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _start(client, project_id: int, **body) -> dict:
    payload = {"folder": "", "use_llm": True, "route": "code", **body}
    r = client.post(f"/api/code/projects/{project_id}/bughunts", json=payload, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


def test_api_flow_rules_plus_ai_findings(auth_client, fake_llm):
    p = _project(auth_client)
    _write(p["slug"], {
        "app.py": "import os\n\ndef get_user(uid):\n    return db.query(uid)\n\nos.system(cmd)\n",
        "web/x.js": "el.innerHTML = data;\n",
        "README.md": "# demo\n",
    })
    fake_llm.json_reply = {"findings": [
        {"file": "app.py", "line": 4, "severity": "HIGH", "title": "IDOR in get_user",
         "description": "No ownership check", "fix": "Check the owner"},
        {"file": "app.py", "line": 6, "severity": "critical", "title": "Command injection via os.system",
         "description": "shell command built from input", "fix": "Use subprocess with a list"},
        {"file": "ghost.py", "line": 1, "severity": "low", "title": "ghost finding"},
    ]}
    hunt = _start(auth_client, p["id"])
    assert hunt["status"] == "queued" and hunt["job_id"] and hunt["route"] == "code"
    drain_jobs()
    h = api_headers(auth_client)
    d = auth_client.get(f"/api/code/bughunts/{hunt['id']}", headers=h).json()
    assert d["status"] == "done", d
    titles = [f["title"] for f in d["findings"]]
    assert "IDOR in get_user" in titles and "ghost finding" not in titles
    confirmed = next(f for f in d["findings"] if f["rule"] == "py-os-system")
    assert confirmed["source"] == "rule+ai" and confirmed["severity"] == "critical"
    assert any(f["rule"] == "js-innerhtml" for f in d["findings"])
    assert d["counts"]["total"] == len(d["findings"]) and d["files_scanned"] == 3 and d["llm_files"] == 2
    assert "AI review covered all 2" in d["llm_note"]
    assert d["findings"][0]["severity"] == "critical"  # sorted by severity
    assert fake_llm.calls and "DATA" in fake_llm.calls[0][0]["content"]
    page = auth_client.get(f"/api/code/projects/{p['id']}/bughunts?limit=5", headers=h).json()
    assert page["items"][0]["id"] == hunt["id"] and "next_offset" in page and "findings" not in page["items"][0]
    exported = auth_client.get(f"/api/code/bughunts/{hunt['id']}/csv", headers=h)
    assert exported.status_code == 200 and exported.headers["content-type"].startswith("text/csv")
    assert "attachment" in exported.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(exported.text.lstrip("\ufeff"))))
    assert rows[0][0] == "id" and len(rows) == len(d["findings"]) + 1
    assert auth_client.delete(f"/api/code/bughunts/{hunt['id']}", headers=api_headers(auth_client)).status_code == 200
    assert auth_client.get(f"/api/code/bughunts/{hunt['id']}", headers=h).status_code == 404
    assert auth_client.get(f"/api/code/bughunts/{hunt['id']}/csv", headers=h).status_code == 404


def test_llm_unavailable_still_finishes_with_rule_findings(auth_client, monkeypatch):
    from app.services import llm_router

    async def unavailable(self, *args, **kwargs):
        raise llm_router.LLMUnavailable("No AI model could answer right now (test)")

    monkeypatch.setattr(llm_router.LLMRouter, "json", unavailable)
    p = _project(auth_client)
    _write(p["slug"], {"app.py": "eval(x)\n"})
    hunt = _start(auth_client, p["id"], route="general")
    drain_jobs()
    d = auth_client.get(f"/api/code/bughunts/{hunt['id']}", headers=api_headers(auth_client)).json()
    assert d["status"] == "done" and d["llm_files"] == 0
    assert "unavailable" in d["llm_note"] and [f["rule"] for f in d["findings"]] == ["py-eval"]


def test_invalid_ai_answers_are_counted_not_fatal(auth_client, monkeypatch):
    from app.services import llm_router

    async def bad_json(self, *args, **kwargs):
        raise ValueError("model did not return valid JSON")

    monkeypatch.setattr(llm_router.LLMRouter, "json", bad_json)
    p = _project(auth_client)
    _write(p["slug"], {"app.py": "exec(x)\n"})
    hunt = _start(auth_client, p["id"])
    drain_jobs()
    d = auth_client.get(f"/api/code/bughunts/{hunt['id']}", headers=api_headers(auth_client)).json()
    assert d["status"] == "done" and "could not be reviewed" in d["llm_note"]
    assert [f["rule"] for f in d["findings"]] == ["py-exec"]


def test_ai_review_respects_file_caps(auth_client, fake_llm, monkeypatch):
    monkeypatch.setattr(L, "BUGHUNT_LLM_MAX_FILES", 1)
    fake_llm.json_reply = {"findings": []}
    p = _project(auth_client)
    _write(p["slug"], {"a.py": "x = 1\n", "b.py": "y = 2\n", "tests/test_a.py": "assert True\n"})
    hunt = _start(auth_client, p["id"])
    drain_jobs()
    d = auth_client.get(f"/api/code/bughunts/{hunt['id']}", headers=api_headers(auth_client)).json()
    assert d["llm_files"] == 1 and "1 of 3" in d["llm_note"]
    assert "=== FILE: a.py ===" in fake_llm.calls[-1][1]["content"]  # application code before tests


def test_folder_scope_and_ai_off(auth_client):
    p = _project(auth_client)
    _write(p["slug"], {"src/app.py": "eval(x)\n", "other/b.py": "exec(y)\n"})
    hunt = _start(auth_client, p["id"], folder="src", use_llm=False)
    assert hunt["folder"] == "src"
    drain_jobs()
    d = auth_client.get(f"/api/code/bughunts/{hunt['id']}", headers=api_headers(auth_client)).json()
    assert d["status"] == "done" and {f["file"] for f in d["findings"]} == {"src/app.py"}
    assert d["files_scanned"] == 1 and "switched off" in d["llm_note"]


@pytest.mark.parametrize("folder", ["../x", "/etc", "..\\..\\Windows", ".git", "C:/Windows", "src/../../x",
                                    "missing-folder", "CON"])
def test_folder_traversal_and_missing_folders_refused(auth_client, folder):
    p = _project(auth_client)
    _write(p["slug"], {"src/app.py": "x = 1\n"})
    r = auth_client.post(f"/api/code/projects/{p['id']}/bughunts", json={"folder": folder, "use_llm": False},
                         headers=api_headers(auth_client))
    assert r.status_code == 400, (folder, r.text)


def test_bad_route_unknown_project_and_rate_limit(auth_client):
    p = _project(auth_client)
    h = api_headers(auth_client)
    assert auth_client.post(f"/api/code/projects/{p['id']}/bughunts", json={"route": "claude"},
                            headers=h).status_code == 422
    assert auth_client.post("/api/code/projects/999999/bughunts", json={}, headers=h).status_code == 404
    assert auth_client.get("/api/code/bughunts/999999", headers=h).status_code == 404
    codes = [auth_client.post(f"/api/code/projects/{p['id']}/bughunts", json={"folder": "missing"},
                              headers=api_headers(auth_client)).status_code for _ in range(7)]
    assert codes[:6] == [400] * 6 and codes[6] == 429


def test_old_runs_are_pruned(auth_client, monkeypatch):
    monkeypatch.setattr(L, "BUGHUNT_RUNS_KEPT", 2)
    p = _project(auth_client)
    _write(p["slug"], {"a.py": "x = 1\n"})
    ids = []
    for _ in range(3):
        ids.append(_start(auth_client, p["id"], use_llm=False)["id"])
        drain_jobs()
    items = auth_client.get(f"/api/code/projects/{p['id']}/bughunts", headers=api_headers(auth_client)).json()["items"]
    assert [h["id"] for h in items] == [ids[2], ids[1]]


def test_tool_bug_hunt_runs_inline_and_reports(auth_client, fake_llm):
    from app.skills.tools import ToolContext

    fake_llm.json_reply = {"findings": []}
    p = _project(auth_client)
    _write(p["slug"], {"app.py": "x = eval(data)\n"})
    steps: list[str] = []

    async def step(message: str) -> None:
        steps.append(message)

    res = asyncio.run(bughunt.tool_bug_hunt(ToolContext(user_id=1, step=step), p["slug"]))
    assert res["ok"] is True, res
    assert res["counts"]["high"] >= 1 and res["top"][0]["title"] == "eval() on a dynamic value"
    assert res["url"] == f"/code/p/{p['id']}/bughunt?hunt={res['hunt_id']}"
    assert res["artifacts"] == [{"type": "link", "url": res["url"], "title": "Bug hunt report"}]
    assert steps and any("pre-scan" in s.lower() for s in steps)
    stored = auth_client.get(f"/api/code/bughunts/{res['hunt_id']}", headers=api_headers(auth_client)).json()
    assert stored["status"] == "done"
    missing = asyncio.run(bughunt.tool_bug_hunt(ToolContext(user_id=1), "no-such-project-" + uuid.uuid4().hex))
    assert missing["ok"] is False and "not found" in missing["error"]


def test_page_renders_with_disclaimer(auth_client):
    p = _project(auth_client)
    r = auth_client.get(f"/code/p/{p['id']}/bughunt", headers={"accept": "text/html"})
    assert r.status_code == 200
    assert "code-bughunt.js" in r.text and "not a security audit" in r.text and 'data-ai-send' in r.text
    body = r.text.split('id="code-page"', 1)[1].split("</main>", 1)[0]
    assert "onclick=" not in body and ' style="' not in body
    assert auth_client.get("/code/p/999999/bughunt", headers={"accept": "text/html"}).status_code == 404


def test_requires_login(client):
    accept_json = {"Accept": "application/json"}
    assert client.get("/api/code/projects/1/bughunts", headers=accept_json).status_code == 401
    assert client.get("/api/code/bughunts/1", headers=accept_json).status_code == 401
    assert client.get("/api/code/bughunts/1/csv", headers=accept_json).status_code == 401
    r = client.get("/code/p/1/bughunt", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code in (302, 303, 307) and "login" in r.headers["location"]


def test_post_and_delete_without_csrf_are_refused(auth_client):
    p = _project(auth_client)
    no_csrf = {"Accept": "application/json", "Origin": "http://testserver"}
    assert auth_client.post(f"/api/code/projects/{p['id']}/bughunts", json={}, headers=no_csrf).status_code == 403
    hunt = _start(auth_client, p["id"], use_llm=False)
    assert auth_client.delete(f"/api/code/bughunts/{hunt['id']}", headers=no_csrf).status_code == 403
    drain_jobs()

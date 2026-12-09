from __future__ import annotations

import ipaddress
import json
import os
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .common import DistilError, sha

SOURCE_BYTES = 2_000_000
TEXT_SUFFIXES = {".md", ".txt", ".rst", ".html", ".json", ".jsonl", ".vtt", ".srt"}
DOC_SUFFIXES = {".md", ".txt", ".rst"}
SKIP = {"node_modules", "vendor", "dist", "build", "archive", "backups", "__pycache__"}
SENSITIVE = re.compile(r"(?i)(credentials?|secrets?|tokens?|auth|private[-_]?key|\.env)(?:[._-]|$)")
SECRET_VALUE = re.compile(
    r"(?i)(?:\b(?:gh[pousr]_|sk-[a-z0-9_-]{10}|github_pat_|AKIA)[a-z0-9_-]{12,}"
    r"|(?:api[_ -]?key|access[_ -]?token|password)\s*[:=]\s*[^\s,;]{8,})"
)


def redact(text):
    return SECRET_VALUE.sub("[redacted]", text)


def codex_home():
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


def public_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError as exc:
        raise DistilError("Invalid source URL.") from exc
    if (
        parts.scheme != "https" or parts.username or parts.password or port not in (None, 443)
        or "." not in host or host.endswith((".local", ".localhost", ".internal", ".test"))
        or parts.query and SECRET_VALUE.search(parts.query)
    ):
        raise DistilError("Use a public HTTPS source URL without credentials.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return parts
    if not address.is_global:
        raise DistilError("A source URL must address a public host.")
    return parts


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, *, timeout=15):
    public_url(url)
    request = Request(url, headers={"User-Agent": "distil-tool/0.1", "Accept": "*/*"})
    with build_opener(PublicRedirect()).open(request, timeout=timeout) as response:
        public_url(response.geturl())
        data = response.read(SOURCE_BYTES + 1)
        if len(data) > SOURCE_BYTES:
            raise DistilError("Source exceeds 2 MB. Supply a focused excerpt with its origin.")
        return data, response.headers.get_content_type(), response.geturl()


def github_raw(url):
    parts = public_url(url)
    if parts.hostname != "github.com":
        return url
    path = parts.path.strip("/").split("/")
    if len(path) < 2:
        return url
    owner, repo = path[:2]
    if len(path) == 2 or path[2:] == ["tree", "HEAD"]:
        return f"https://raw.githubusercontent.com/{owner}/{repo.removesuffix('.git')}/HEAD/README.md"
    if len(path) >= 5 and path[2] in {"blob", "raw"}:
        return "https://raw.githubusercontent.com/" + "/".join(path[:2] + path[3:])
    return url


class PageText(HTMLParser):
    BLOCKS = {"p", "li", "article", "section", "main", "pre", "br", "tr", *[f"h{i}" for i in range(1, 7)]}
    HIDE = {"script", "style", "head", "nav", "footer", "svg", "noscript"}

    def __init__(self):
        super().__init__()
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDE:
            self.hidden.append(tag)
        elif tag in self.BLOCKS and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()
        elif tag in self.BLOCKS and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def text(self):
        return "\n".join(line.strip() for line in "".join(self.parts).splitlines() if line.strip())


def text_from_bytes(data, html=False):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DistilError("Source is not UTF-8 text. Supply a UTF-8 excerpt or transcript.") from exc
    if "\0" in text or text.startswith("%PDF"):
        raise DistilError("Supply a text excerpt, transcript, or accessible HTML version.")
    if html:
        parser = PageText()
        parser.feed(text)
        return parser.text()
    return text


def read_text_file(path):
    if path.stat().st_size > SOURCE_BYTES:
        raise DistilError("Source exceeds 2 MB. Supply a focused excerpt.")
    data = path.read_bytes()
    return data, text_from_bytes(data, path.suffix.lower() == ".html")


def relevance(text, terms):
    folded = text.casefold()
    return sum(min(folded.count(term), 4) for term in terms)


def snippets(text, terms, budget):
    lines = text.splitlines()
    if len(text) <= budget:
        return [{"line": 1, "text": text}]
    # Include the beginning for identity and scope, then bounded windows with provenance.
    windows = [(start, "\n".join(lines[start : start + 36])) for start in range(0, len(lines), 36)]
    ranked = [windows[0], *sorted(windows[1:], key=lambda row: -relevance(row[1], terms))]
    chosen = []
    for start, fragment in ranked[:4]:
        fragment = fragment[: min(budget, 2600)]
        if fragment.strip():
            chosen.append({"line": start + 1, "text": fragment})
            budget -= len(fragment)
        if budget <= 0:
            break
    return sorted(chosen, key=lambda row: row["line"])


class Corpus:
    def __init__(self, keywords, snapshot=None):
        self.terms = tuple(dict.fromkeys(term.casefold().strip() for term in keywords if len(term.strip()) >= 2))
        self.sources = list(snapshot["sources"]) if snapshot else []
        self.gaps = list(snapshot["gaps"]) if snapshot else []
        self._locators = {(row["kind"], row["locator"]) for row in self.sources}

    def add(self, kind, locator, title, text, digest, *, budget, line_basis="source text"):
        if (kind, locator) in self._locators:
            return
        if not text.strip():
            raise DistilError("Source contains no readable evidence.")
        self._locators.add((kind, locator))
        prefix = {"teacher": "T", "context": "C", "history": "H"}[kind]
        self.sources.append({
            "id": f"{prefix}{len(self.sources) + 1:02d}",
            "kind": kind,
            "locator": locator,
            "title": title,
            "sha256": digest,
            "line_basis": line_basis,
            "snippets": snippets(redact(text), self.terms, budget),
        })

    def ingest(self, spec, kind, *, budget=7200):
        locator = spec["locator"]
        try:
            if locator.startswith("https://"):
                if kind != "teacher":
                    raise DistilError("Project context and history sources must be local.")
                data, media_type, fetched = fetch(github_raw(locator))
                html = media_type == "text/html"
                content = text_from_bytes(data, html)
                title = spec.get("title") or unquote(urlsplit(fetched).path.rsplit("/", 1)[-1])
                self.add(kind, locator, title, content, sha(data), budget=budget,
                         line_basis="extracted HTML text" if html else "source text")
            else:
                path = Path(locator).resolve()
                if path.suffix.lower() not in TEXT_SUFFIXES:
                    raise DistilError("Use UTF-8 Markdown, HTML, JSON, text, or existing subtitles.")
                data, content = read_text_file(path)
                title = spec.get("title") or path.name
                self.add(kind, str(path), title, content, sha(data), budget=budget,
                         line_basis="extracted HTML text" if path.suffix.lower() == ".html" else "source text")
        except (DistilError, OSError, ValueError) as exc:
            self.gaps.append({"kind": kind, "locator": locator, "reason": str(exc)})

    def payload(self):
        return {"sources": self.sources, "gaps": self.gaps}


def project_documents(root, terms, limit):
    ranked = []
    scanned = 0
    if not root.is_dir():
        return []
    for folder, dirs, files in os.walk(root):
        current = Path(folder)
        depth = len(current.relative_to(root).parts)
        dirs[:] = sorted(
            d for d in dirs
            if depth < 3 and not d.startswith(".") and d.lower() not in SKIP
            and (current / d).resolve().is_relative_to(root)
        )
        for name in sorted(files):
            path = current / name
            if path.suffix.lower() not in DOC_SUFFIXES or SENSITIVE.search(name):
                continue
            try:
                if not path.resolve().is_relative_to(root) or path.stat().st_size > 250_000:
                    continue
                head = path.read_text(encoding="utf-8-sig")[:5500]
            except (OSError, UnicodeError):
                continue
            scanned += 1
            score = relevance(str(path.relative_to(root)), terms) * 3 + relevance(head, terms)
            if name.lower() in {"agents.md", "readme.md"} and depth == 0:
                score += 15
            if score:
                ranked.append((score, path))
            if scanned >= 250:
                break
        if scanned >= 250:
            break
    return [path for _, path in sorted(ranked, key=lambda item: (-item[0], str(item[1])))[:limit]]


def skill_inventory(corpus, project):
    homes = (
        project / ".agents" / "skills", project / ".codex" / "skills",
        Path.home() / ".agents" / "skills", codex_home() / "skills",
    )
    by_name = {}
    for home in homes:
        if not home.is_dir():
            continue
        for path in sorted(home.glob("*/SKILL.md")):
            if path.parent.name.startswith(".") or path.parent.name == "distil-tool":
                continue
            try:
                if path.stat().st_size > 250_000:
                    continue
                head = path.read_text(encoding="utf-8-sig").split("\n---", 1)[0][:1200]
            except (OSError, UnicodeError):
                continue
            by_name.setdefault(path.parent.name, (path, head))
    if not by_name:
        corpus.gaps.append({"kind": "context", "locator": "installed Skills", "reason": "No Skill files found."})
        return
    inventory = "\n".join(f"{name}: {' '.join(head.splitlines()[1:])}" for name, (_, head) in by_name.items())
    corpus.add("context", "installed-skills-inventory", "Installed skill inventory", inventory,
               sha(inventory), budget=6500, line_basis="inventory entries")
    ranked = sorted(
        ((relevance(name + "\n" + head, corpus.terms), name, path) for name, (path, head) in by_name.items()),
        key=lambda row: (-row[0], row[1]),
    )
    for score, name, path in ranked[:5]:
        if score:
            corpus.ingest({"locator": str(path), "title": name}, "context", budget=3600)


def session_messages(path, project, terms):
    """Use user turns and final responses. Ignore prompts, tools, and reasoning records."""
    with path.open(encoding="utf-8-sig") as stream:
        first = json.loads(stream.readline())
        cwd = first.get("payload", {}).get("cwd")
        if first.get("type") != "session_meta" or not cwd:
            return ""
        if project is not None and not Path(cwd).resolve().is_relative_to(project):
            return ""
        matches = []
        for line in stream:
            if len(line) > 160_000:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            payload = event.get("payload", {})
            if event.get("type") != "response_item" or payload.get("type") != "message":
                continue
            role = payload.get("role")
            if role not in {"user", "assistant"} or (role == "assistant" and payload.get("phase") != "final_answer"):
                continue
            message = " ".join(
                item.get("text", "") for item in payload.get("content", [])
                if item.get("type") in {"input_text", "output_text"}
            )
            if "<environment_context>" in message or message.startswith("<external_codex_apps_"):
                continue
            if relevance(message, terms):
                label = "user" if role == "user" else "assistant report, verify independently"
                matches.append(f"{event.get('timestamp', '')} {label}\n{message[:1400]}")
        return "\n\n".join(matches[-4:])


def scoped_history(corpus, project):
    root = codex_home() / "sessions"
    found = 0
    start = datetime.now(timezone.utc)
    candidates = []
    for days_ago in range(31):
        day = start - timedelta(days=days_ago)
        folder = root / day.strftime("%Y/%m/%d")
        if folder.is_dir():
            candidates.extend(sorted(folder.glob("rollout-*.jsonl"), reverse=True)[:100])
    for path in candidates[:500]:
        try:
            if path.stat().st_size > 15_000_000:
                continue
            text = session_messages(path, project, corpus.terms)
        except (OSError, ValueError, TypeError):
            continue
        if text:
            corpus.add("history", str(path), "Relevant Codex session", text, sha(text),
                       budget=2700, line_basis="extracted dated messages")
            found += 1
            if found >= 3:
                break
    if not found:
        corpus.gaps.append({
            "kind": "history", "locator": str(project),
            "reason": "No matching user/final messages in the bounded scan of recent Codex sessions.",
        })


def collect_context(corpus, project, context, history, *, auto_context, auto_history):
    if auto_context:
        for path in project_documents(project, corpus.terms, 5):
            corpus.ingest({"locator": str(path)}, "context", budget=3700)
        skill_inventory(corpus, project)
    for locator in context:
        path = Path(locator)
        if path.is_dir():
            selected = project_documents(path.resolve(), corpus.terms, 6)
            if not selected:
                corpus.gaps.append({"kind": "context", "locator": locator, "reason": "No relevant readable documents."})
            for document in selected:
                corpus.ingest({"locator": str(document)}, "context", budget=4500)
        else:
            corpus.ingest({"locator": locator}, "context")
    for locator in history:
        path = Path(locator)
        if path.name.startswith("rollout-") and path.suffix == ".jsonl":
            try:
                if path.stat().st_size > 15_000_000:
                    raise DistilError("Supply relevant excerpts from this session.")
                text = session_messages(path, None, corpus.terms)
                corpus.add("history", locator, "Supplied Codex session", text, sha(text),
                           budget=5000, line_basis="extracted dated messages")
            except (OSError, ValueError, DistilError) as exc:
                corpus.gaps.append({"kind": "history", "locator": locator, "reason": str(exc)})
        else:
            corpus.ingest({"locator": locator}, "history", budget=5000)
    if auto_history:
        scoped_history(corpus, project)

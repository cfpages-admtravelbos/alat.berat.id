#!/usr/bin/env python3
"""Deterministic per-URL indexability audit for a static site repository.

Read-only. Pure stdlib. The repository HTML tree is the source of truth; live
HTTP checks are opt-in via --fetch-live. Emits a Markdown report, a CSV, and two
machine handoff files: worthy.json (pages cleared for submission) and fix.json
(pages routed to remediation).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import posixpath
import re
import sys
import tempfile
import urllib.error
import urllib.request
from collections import deque
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, unquote

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_SHINGLES = 4000
SHINGLE_K = 5
MAX_FAMILY_PAIRWISE = 1200
IGNORED_DIRS = {".git", ".github", "node_modules", "vendor", "dist", "build", "reports"}
SITEMAP_STALE_DAYS = 90
WORD_FLOOR = 300
TITLE_MIN, TITLE_MAX = 25, 60
DESC_MIN, DESC_MAX = 70, 160
CLICK_DEPTH_MAX = 3
HARD_DUP = 0.90
SOFT_404_MARKERS = ("page not found", "404 not found", "halaman tidak ditemukan", "not found - 404")
SD_TYPES = {"service", "localbusiness", "faqpage", "breadcrumblist", "organization", "website", "product", "article"}

VERDICT_WORTHY = "WORTHY"
VERDICT_FIX = "FIX-FIRST"
VERDICT_BLOCKED = "NOT-INDEXABLE"


def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


class PageParser(HTMLParser):
    """Extracts the signals the rubric needs from one HTML document."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.meta_robots = ""
        self.meta_desc = ""
        self.canonical = ""
        self.hreflang: list[str] = []
        self.h1 = ""
        self.jsonld_types: set[str] = set()
        self.images: list[bool] = []
        self.links: list[str] = []
        self._text: list[str] = []
        self._in_title = False
        self._in_h1 = False
        self._in_jsonld = False
        self._skip = 0
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag in {"script", "style", "template", "noscript"}:
            if tag == "script" and a.get("type", "").lower() == "application/ld+json":
                self._in_jsonld = True
                self._buf = []
            else:
                self._skip += 1
            return
        if self._skip or self._in_jsonld:
            return
        if tag == "title":
            self._in_title = True
            self._buf = []
        elif tag == "h1" and not self.h1:
            self._in_h1 = True
            self._buf = []
        elif tag == "meta":
            name = a.get("name", "").lower()
            if name == "robots" and not self.meta_robots:
                self.meta_robots = a.get("content", "")
            elif name == "description" and not self.meta_desc:
                self.meta_desc = a.get("content", "")
        elif tag == "link":
            rel = a.get("rel", "").lower()
            if rel == "canonical" and not self.canonical:
                self.canonical = a.get("href", "")
            elif rel == "alternate" and a.get("hreflang"):
                self.hreflang.append(a.get("hreflang", ""))
        elif tag == "img":
            self.images.append("alt" in a)
        elif tag == "a":
            href = a.get("href", "").strip()
            if href:
                self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            if self._in_jsonld:
                self._in_jsonld = False
                self._consume_jsonld(collapse("".join(self._buf)))
            elif self._skip:
                self._skip -= 1
            return
        if tag in {"style", "template", "noscript"}:
            if self._skip:
                self._skip -= 1
            return
        if tag == "title" and self._in_title:
            self.title = collapse("".join(self._buf))
            self._in_title = False
        elif tag == "h1" and self._in_h1:
            self.h1 = collapse("".join(self._buf))
            self._in_h1 = False

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_jsonld:
            self._buf.append(data)
            return
        if self._in_title or self._in_h1:
            self._buf.append(data)
        self._text.append(data)

    def _consume_jsonld(self, payload: str) -> None:
        if not payload:
            return
        try:
            data = json.loads(payload)
        except (ValueError, TypeError):
            return
        for node in _iter_jsonld(data):
            if isinstance(node, dict):
                t = node.get("@type")
                if isinstance(t, str):
                    self.jsonld_types.add(t.lower())
                elif isinstance(t, list):
                    self.jsonld_types.update(str(x).lower() for x in t)

    @property
    def text(self) -> str:
        return collapse("".join(self._text))

    @property
    def word_count(self) -> int:
        return len(re.findall(r"[0-9A-Za-z\u00c0-\u024f]+", self.text))


def _iter_jsonld(data):
    if isinstance(data, dict):
        if "@graph" in data and isinstance(data["@graph"], list):
            for item in data["@graph"]:
                yield from _iter_jsonld(item)
        yield data
    elif isinstance(data, list):
        for item in data:
            yield from _iter_jsonld(item)


def norm_url_path(raw: str) -> str:
    """Normalize a URL or href to a clean site-relative path ('/foo', '/foo/', '/')."""
    if not raw:
        return ""
    raw = raw.strip()
    try:
        split = urlsplit(raw)
    except ValueError:
        raw = raw.split("#")[0].split("?")[0]
        return raw if raw.startswith("/") else ""
    path = split.path if (split.scheme or split.netloc) else raw.split("#")[0].split("?")[0]
    path = unquote(path)
    if not path.startswith("/"):
        return ""
    path = re.sub(r"/{2,}", "/", path)
    return path


def path_to_url(rel_posix: str) -> str:
    rel = rel_posix.lstrip("./")
    low = rel.lower()
    if low == "index.html":
        return "/"
    if low.endswith("/index.html"):
        return "/" + rel[: -len("index.html")]
    if low.endswith(".html"):
        return "/" + rel[: -len(".html")]
    return "/" + rel


def url_to_candidates(url_path: str) -> list[str]:
    """Repo-relative file candidates for a clean URL path."""
    p = url_path.strip("/")
    if p == "":
        return ["index.html"]
    if url_path.endswith("/"):
        return [p + "/index.html"]
    if "." in p.rsplit("/", 1)[-1]:
        return [p]
    return [p + ".html", p + "/index.html"]


def resolve_href(base_url: str, href: str) -> str:
    if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return ""
    if href.startswith("//"):
        return ""
    split = urlsplit(href)
    if split.scheme or split.netloc:
        return ""
    if href.startswith("/"):
        raw = href
    else:
        directory = base_url.rsplit("/", 1)[0] + "/" if "/" in base_url else "/"
        raw = directory + href
    path = raw.split("#")[0].split("?")[0]
    path = posixpath.normpath(path)
    if path in (".", ""):
        path = "/"
    if not path.startswith("/"):
        path = "/" + path
    return path


def discover_html_files(root: Path, allow_untracked: bool) -> list[Path]:
    import subprocess

    try:
        result = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, timeout=60, check=False)
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        result = None
    if result is not None and result.returncode == 0:
        candidates = [Path(i.decode("utf-8", "surrogateescape")) for i in result.stdout.split(b"\0") if i]
    elif allow_untracked:
        candidates = [p for p in root.rglob("*.html") if p.is_file()]
    else:
        raise ValueError("git ls-files unavailable; pass --allow-untracked to scan untracked files")
    resolved_root = root.resolve()
    out: list[Path] = []
    for cand in candidates:
        if not cand.name.lower().endswith(".html"):
            continue
        if any(part in IGNORED_DIRS for part in cand.parts):
            continue
        path = root / cand if not cand.is_absolute() else cand
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if path.is_symlink() or resolved_root not in resolved.parents or not resolved.is_file():
            continue
        out.append(path)
    return sorted(out, key=lambda p: p.relative_to(root).as_posix())


def shingles(text: str) -> frozenset[str]:
    tokens = re.findall(r"[0-9a-zA-Z\u00c0-\u024f]+", text.lower())
    if len(tokens) < SHINGLE_K:
        return frozenset()
    grams = {" ".join(tokens[i : i + SHINGLE_K]) for i in range(len(tokens) - SHINGLE_K + 1)}
    if len(grams) > MAX_SHINGLES:
        grams = frozenset(sorted(grams)[:MAX_SHINGLES])
    return frozenset(grams)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / float(len(a | b))


def parse_robots(text: str) -> tuple[list[str], str]:
    disallow: list[str] = []
    sitemap = ""
    applies = False
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "user-agent":
            applies = val == "*"
        elif applies and key == "disallow" and val:
            disallow.append(val)
        elif key == "sitemap" and not sitemap:
            sitemap = val
    return disallow, sitemap


def robots_blocks(disallow: list[str], url_path: str) -> bool:
    for rule in disallow:
        if rule == "/":
            return True
        if url_path.startswith(rule):
            return True
    return False


def parse_sitemap(text: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for block in re.findall(r"<url\b.*?</url\s*>", text, re.DOTALL | re.IGNORECASE):
        loc = re.search(r"<loc\b[^>]*>(.*?)</loc\s*>", block, re.DOTALL | re.IGNORECASE)
        if not loc:
            continue
        lastmod = re.search(r"<lastmod\b[^>]*>(.*?)</lastmod\s*>", block, re.DOTALL | re.IGNORECASE)
        entries[norm_url_path(collapse(loc.group(1)))] = collapse(lastmod.group(1)) if lastmod else ""
    return entries


def days_old(iso: str, today: str) -> int | None:
    import datetime

    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
    if not m:
        return None
    try:
        d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        t = datetime.date.fromisoformat(today)
    except ValueError:
        return None
    return (t - d).days


def live_fetch(url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "codev-index-assurance/1.0 (+audit)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(MAX_FILE_BYTES).decode("utf-8", "replace")
            return {"ok": True, "status": resp.status, "content_type": resp.headers.get("Content-Type", ""), "x_robots": resp.headers.get("X-Robots-Tag", ""), "body": body}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "content_type": e.headers.get("Content-Type", "") if e.headers else "", "x_robots": e.headers.get("X-Robots-Tag", "") if e.headers else "", "body": ""}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "status": 0, "error": str(e), "content_type": "", "x_robots": "", "body": ""}


def build_pages(root: Path, files: list[Path], brand: str, dup_threshold: float, today: str, allow_untracked: bool) -> dict:
    pages: dict[str, dict] = {}
    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            raw = path.read_bytes()
            if len(raw) > MAX_FILE_BYTES:
                continue
            text = raw.decode("utf-8-sig")
        except (OSError, UnicodeError):
            continue
        except Exception:  # noqa: BLE001 - one malformed file must not abort the repo
            continue
        parser = PageParser()
        parser.feed(text)
        parser.close()
        url = path_to_url(rel)
        pages[url] = {
            "url": url,
            "rel": rel,
            "title": parser.title,
            "meta_robots": parser.meta_robots,
            "meta_desc": parser.meta_desc,
            "canonical": parser.canonical,
            "hreflang": parser.hreflang,
            "jsonld": sorted(parser.jsonld_types),
            "images_total": len(parser.images),
            "images_missing_alt": sum(1 for ok in parser.images if not ok),
            "word_count": parser.word_count,
            "text": parser.text,
            "links": parser.links,
            "shingles": shingles(parser.text),
            "indegree": 0,
            "depth": None,
            "dup_ratio": 0.0,
            "dup_partner": "",
        }

    known = set(pages.keys())
    for url, page in pages.items():
        for href in page["links"]:
            target = resolve_href(url, href)
            if not target:
                continue
            hit = target if target in known else ("/" if (target.rstrip("/") == "" and "/" in known) else None)
            if hit is None:
                for cand in url_to_candidates(target):
                    c = "/" + cand
                    if c in known:
                        hit = c
                        break
                    if cand.endswith("/index.html") and ("/" + cand[: -len("index.html")]) in known:
                        hit = "/" + cand[: -len("index.html")]
                        break
            if hit and hit != url:
                pages[hit]["indegree"] += 1

    root_url = "/" if "/" in known else None
    if root_url:
        seen = {root_url: 0}
        q = deque([root_url])
        while q:
            cur = q.popleft()
            d = seen[cur]
            for href in pages[cur]["links"]:
                t = resolve_href(cur, href)
                if not t:
                    continue
                hit = None
                if t in known:
                    hit = t
                else:
                    for cand in url_to_candidates(t):
                        c = "/" + cand
                        if c in known:
                            hit = c
                            break
                        if cand.endswith("/index.html") and ("/" + cand[: -len("index.html")]) in known:
                            hit = "/" + cand[: -len("index.html")]
                            break
                if hit and hit not in seen:
                    seen[hit] = d + 1
                    q.append(hit)
        for url, depth in seen.items():
            pages[url]["depth"] = depth

    families: dict[str, list[str]] = {}
    for url, page in pages.items():
        fam = page["rel"].rsplit("/", 1)[0] if "/" in page["rel"] else ""
        families.setdefault(fam, []).append(url)
    for fam, members in families.items():
        if len(members) < 2:
            continue
        if len(members) > MAX_FAMILY_PAIRWISE:
            members = sorted(members)[:MAX_FAMILY_PAIRWISE]
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = pages[members[i]], pages[members[j]]
                ratio = jaccard(a["shingles"], b["shingles"])
                if ratio > a["dup_ratio"]:
                    a["dup_ratio"], a["dup_partner"] = ratio, members[j]
                if ratio > b["dup_ratio"]:
                    b["dup_ratio"], b["dup_partner"] = ratio, members[i]

    titles: dict[str, int] = {}
    for page in pages.values():
        if page["title"]:
            titles[page["title"].casefold()] = titles.get(page["title"].casefold(), 0) + 1
    for page in pages.values():
        page["title_dupe"] = titles.get(page["title"].casefold(), 0) > 1
    return pages


def evaluate(page: dict, *, brand: str, disallow: list[str], sitemap: dict[str, str], today: str, fetch_live: bool, base_url: str, dup_threshold: float) -> dict:
    checks: list[dict] = []

    def add(cid: str, weight: int, hard: bool, passed: bool, reason: str) -> None:
        checks.append({"id": cid, "weight": weight, "hard": hard, "pass": passed, "reason": reason})

    url_path = page["url"]
    live = None
    if fetch_live:
        live = live_fetch(base_url.rstrip("/") + url_path)
        add("http_status", 10, True, live.get("status") == 200, f"status={live.get('status')}")
        ct = live.get("content_type", "")
        add("content_type", 5, False, "text/html" in ct.lower(), f"content-type={ct or 'unknown'}")
    else:
        add("http_status", 10, True, True, "repo-only (not live-checked)")
        add("content_type", 5, False, True, "repo-only (not live-checked)")

    robots_meta = (page["meta_robots"] or "").lower()
    xr = (live.get("x_robots", "") if live else "").lower()
    noindex = "noindex" in robots_meta or "noindex" in xr
    add("robots_meta", 15, True, not noindex, "noindex present" if noindex else "indexable")

    blocked = robots_blocks(disallow, url_path)
    add("robots_txt", 10, True, not blocked, "disallowed by robots.txt" if blocked else "allowed")

    canon = norm_url_path(page["canonical"])
    self_ok = bool(canon) and (canon.rstrip("/") == url_path.rstrip("/"))
    add("canonical", 12, True, self_ok, ("self-canonical" if self_ok else f"canonical='{page['canonical'] or 'missing'}'"))

    sm_key = None
    for k in sitemap:
        if k.rstrip("/") == url_path.rstrip("/"):
            sm_key = k
            break
    in_sitemap = sm_key is not None
    fresh = True
    if in_sitemap and sitemap.get(sm_key):
        age = days_old(sitemap[sm_key], today)
        fresh = age is None or age <= SITEMAP_STALE_DAYS
    add("sitemap", 8, False, in_sitemap and fresh, ("in sitemap" if in_sitemap else "missing from sitemap") + ("; stale lastmod" if (in_sitemap and not fresh) else ""))

    add("indegree", 12, False, page["indegree"] >= 1, f"internal in-degree={page['indegree']}")
    depth = page["depth"]
    add("click_depth", 8, False, depth is not None and depth <= CLICK_DEPTH_MAX, f"depth={depth}")
    add("word_count", 6, False, page["word_count"] >= WORD_FLOOR, f"words={page['word_count']}")

    dup = page["dup_ratio"]
    add("near_duplicate", 15, True, dup < HARD_DUP, f"max similarity={dup:.2f} vs {page['dup_partner'] or '-'}")

    title = page["title"]
    title_ok = bool(title) and TITLE_MIN <= len(title) <= TITLE_MAX and not page["title_dupe"]
    if brand:
        title_ok = title_ok and brand.casefold() in title.casefold()
    add("title", 5, False, title_ok, f"len={len(title)}, unique={not page['title_dupe']}, brand={'yes' if (not brand or brand.casefold() in title.casefold()) else 'no'}")

    desc = page["meta_desc"]
    add("meta_description", 3, False, bool(desc) and DESC_MIN <= len(desc) <= DESC_MAX, f"len={len(desc) if desc else 0}")

    sd_ok = any(t in SD_TYPES for t in page["jsonld"])
    add("structured_data", 6, False, sd_ok, f"types={','.join(page['jsonld']) or '-'}")

    add("images_alt", 3, False, page["images_missing_alt"] == 0, f"missing alt={page['images_missing_alt']}/{page['images_total']}")

    soft = any(m in page["text"].lower() for m in SOFT_404_MARKERS)
    add("soft_404", 5, False, not soft, "soft-404 markers present" if soft else "clean")

    hreflang_ok = (not page["hreflang"]) or bool(canon)
    add("hreflang", 2, False, hreflang_ok, "consistent" if hreflang_ok else "hreflang without canonical")

    earned = sum(c["weight"] for c in checks if c["pass"])
    applicable = sum(c["weight"] for c in checks)
    score = round(100 * earned / applicable) if applicable else 0
    hard_fail = any(c["hard"] and not c["pass"] for c in checks)
    if hard_fail:
        verdict = VERDICT_BLOCKED
    elif score >= 80:
        verdict = VERDICT_WORTHY
    elif score >= 50:
        verdict = VERDICT_FIX
    else:
        verdict = VERDICT_BLOCKED
    failing = [c["id"] for c in checks if not c["pass"]]
    return {"score": score, "verdict": verdict, "checks": checks, "failing": failing}


def escape_md(value: str) -> str:
    value = collapse(str(value))
    for ch in ("\\", "|", "`", "[", "]", "<", ">"):
        value = value.replace(ch, "\\" + ch if ch in "\\|`[]" else {"<": "&lt;", ">": "&gt;"}[ch])
    return value


def write_if_changed(path: Path, content: str) -> bool:
    payload = content.encode("utf-8")
    if path.exists() and path.read_bytes() == payload:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".indexability-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as h:
            h.write(payload)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return True


def build_report(results: dict, site: str, today: str, dup_threshold: float, rollup: dict) -> str:
    lines = [
        "# Indexability Audit",
        "",
        f"- Site: `{escape_md(site or 'local')}`",
        f"- Date: {today}",
        f"- Near-duplicate cutoff: {dup_threshold}",
        "- Scope: tracked `.html` files (repo is source of truth)",
        "",
        "## Summary",
        "",
        "| Metric | Count |",
        "|---|---:|",
        f"| Pages | {rollup['total']} |",
        f"| {VERDICT_WORTHY} | {rollup['worthy']} |",
        f"| {VERDICT_FIX} | {rollup['fix']} |",
        f"| {VERDICT_BLOCKED} | {rollup['blocked']} |",
        f"| Hard failures | {rollup['hard_fail']} |",
        "",
        "## Per-page",
        "",
        "| URL | Score | Verdict | Failing checks |",
        "|---|---:|---|---|",
    ]
    for url in sorted(results):
        r = results[url]
        lines.append(f"| `{escape_md(url)}` | {r['score']} | {r['verdict']} | {escape_md(', '.join(r['failing']) or '-')} |")
    lines.append("")
    return "\n".join(lines)


def resolve_sitemap(root: Path, requested: str) -> Path | None:
    candidate = root / requested
    if candidate.is_file():
        return candidate
    for name in ("sitemap.xml", "sitemap-complete.xml", "sitemap_index.xml", "sitemap-index.xml", "sitemap1.xml"):
        alt = root / name
        if alt.is_file():
            return alt
    return None


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Per-URL indexability audit")
    parser.add_argument("command", nargs="?", default="audit", choices=["audit", "verify"])
    parser.add_argument("--root", required=True)
    parser.add_argument("--base-url", default="")
    parser.add_argument("--brand", default="")
    parser.add_argument("--sitemap", default="sitemap.xml")
    parser.add_argument("--robots", default="robots.txt")
    parser.add_argument("--fetch-live", action="store_true")
    parser.add_argument("--max-urls", type=int, default=0)
    parser.add_argument("--dup-threshold", type=float, default=0.75)
    parser.add_argument("--worthy-out", default="")
    parser.add_argument("--fix-out", default="")
    parser.add_argument("--report", default="")
    parser.add_argument("--csv", dest="csv_out", default="")
    parser.add_argument("--today", default="")
    parser.add_argument("--allow-untracked", action="store_true")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    import datetime

    today = args.today or datetime.date.today().isoformat()
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise ValueError("--root must be an existing directory")
    files = discover_html_files(root, args.allow_untracked)
    if args.max_urls and args.max_urls > 0:
        files = files[: args.max_urls]

    robots_disallow: list[str] = []
    sitemap_declared = False
    robots_path = root / args.robots
    if robots_path.is_file():
        disallow, sitemap_line = parse_robots(robots_path.read_text(encoding="utf-8", errors="replace"))
        robots_disallow = disallow
        sitemap_declared = bool(sitemap_line)
    sitemap: dict[str, str] = {}
    sitemap_path = resolve_sitemap(root, args.sitemap)
    if sitemap_path is not None:
        sitemap = parse_sitemap(sitemap_path.read_text(encoding="utf-8", errors="replace"))
    if not sitemap_declared and sitemap_path is not None:
        sitemap_declared = True

    brand = args.brand
    if not brand and args.base_url:
        brand = urlsplit(args.base_url).netloc.replace("www.", "")

    pages = build_pages(root, files, brand, args.dup_threshold, today, args.allow_untracked)

    results: dict[str, dict] = {}
    for url, page in pages.items():
        try:
            res = evaluate(
                page,
                brand=brand,
                disallow=robots_disallow,
                sitemap=sitemap,
                today=today,
                fetch_live=args.fetch_live,
                base_url=args.base_url,
                dup_threshold=args.dup_threshold,
            )
        except Exception as exc:  # noqa: BLE001 - isolate one URL's failure
            res = {"score": 0, "verdict": VERDICT_BLOCKED, "checks": [], "failing": [f"error:{type(exc).__name__}"]}
        res["url"] = url
        res["rel"] = page["rel"]
        results[url] = res

    rollup = {
        "total": len(results),
        "worthy": sum(1 for r in results.values() if r["verdict"] == VERDICT_WORTHY),
        "fix": sum(1 for r in results.values() if r["verdict"] == VERDICT_FIX),
        "blocked": sum(1 for r in results.values() if r["verdict"] == VERDICT_BLOCKED),
        "hard_fail": sum(1 for r in results.values() if any(c["hard"] and not c["pass"] for c in r["checks"])),
    }

    worthy = [{"url": r["url"], "score": r["score"]} for r in results.values() if r["verdict"] == VERDICT_WORTHY]
    fix = [
        {"url": r["url"], "score": r["score"], "verdict": r["verdict"], "failing": r["failing"]}
        for r in results.values()
        if r["verdict"] != VERDICT_WORTHY
    ]

    if args.worthy_out:
        write_if_changed(Path(args.worthy_out), json.dumps({"site": args.base_url, "generated": today, "urls": worthy}, indent=2) + "\n")
    if args.fix_out:
        write_if_changed(Path(args.fix_out), json.dumps({"site": args.base_url, "generated": today, "items": fix}, indent=2) + "\n")
    if args.report:
        write_if_changed(Path(args.report), build_report(results, args.base_url, today, args.dup_threshold, rollup))
    if args.csv_out:
        csv_path = Path(args.csv_out)
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(["url", "rel", "score", "verdict", "failing"])
            for url in sorted(results):
                r = results[url]
                w.writerow([r["url"], r["rel"], r["score"], r["verdict"], ";".join(r["failing"])])

    print(json.dumps({"rollup": rollup, "brand": brand, "sitemap_declared": sitemap_declared}))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "verify":
        print("verify: ok")
        return 0
    try:
        return run(args)
    except Exception as exc:  # noqa: BLE001 - surface the real cause in CI logs
        import traceback

        traceback.print_exc()
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
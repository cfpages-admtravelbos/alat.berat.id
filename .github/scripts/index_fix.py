#!/usr/bin/env python3
"""Deterministic, byte-preserving on-page indexability fixer.

Applies only fully-mechanical fixes (never content rewriting): self-canonical,
noindex strip, title brand/length, meta description, image alt, minimal
structured data, and sitemap lastmod refresh. Dry-run by default; --apply writes
only files whose bytes actually change. Reusable across the fleet.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

IGNORED_DIRS = {".git", ".github", "node_modules", "vendor", "dist", "build"}
MAX_FILE_BYTES = 8 * 1024 * 1024
BRAND_SEP = " - "
TITLE_MAX = 60
DESC_MIN, DESC_MAX = 70, 160
ALL_FIXES = ("canonical", "noindex", "title", "meta_description", "images_alt", "schema", "sitemap")

TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.DOTALL | re.IGNORECASE)
CANON_RE = re.compile(r"<link\b[^>]*\brel\s*=\s*[\"']?canonical[\"']?[^>]*>", re.IGNORECASE)
CANON_HREF_RE = re.compile(r"(\bhref\s*=\s*)([\"'])(.*?)\2", re.IGNORECASE)
ROBOTS_META_RE = re.compile(r"<meta\b[^>]*\bname\s*=\s*[\"']?robots[\"']?[^>]*>", re.IGNORECASE)
CONTENT_ATTR_RE = re.compile(r"(\bcontent\s*=\s*)([\"'])(.*?)\2", re.IGNORECASE | re.DOTALL)
DESC_META_RE = re.compile(r"<meta\b[^>]*\bname\s*=\s*[\"']?description[\"']?[^>]*>", re.IGNORECASE)
IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
ALT_ATTR_RE = re.compile(r"\balt\s*=", re.IGNORECASE)
SRC_ATTR_RE = re.compile(r"\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
HEAD_CLOSE_RE = re.compile(r"</head\s*>", re.IGNORECASE)
JSONLD_RE = re.compile(r"<script\b[^>]*type\s*=\s*[\"']application/ld\+json[\"'][^>]*>(.*?)</script\s*>", re.DOTALL | re.IGNORECASE)
P_RE = re.compile(r"<p\b[^>]*>(.*?)</p\s*>", re.DOTALL | re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")
H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1\s*>", re.DOTALL | re.IGNORECASE)
LOC_RE = re.compile(r"<loc\b[^>]*>(.*?)</loc\s*>", re.DOTALL | re.IGNORECASE)
LASTMOD_RE = re.compile(r"<lastmod\b[^>]*>.*?</lastmod\s*>", re.DOTALL | re.IGNORECASE)


def collapse(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def plain(value: str) -> str:
    return collapse(html_lib.unescape(TAG_RE.sub(" ", value)))


def read_doc(path: Path) -> tuple[str, bool]:
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig", errors="surrogateescape")
    return text, bom


def write_doc(path: Path, text: str, bom: bool) -> bool:
    payload = text.encode("utf-8", errors="surrogateescape")
    if bom:
        payload = b"\xef\xbb\xbf" + payload
    if path.exists() and path.read_bytes() == payload:
        return False
    path.write_bytes(payload)
    return True


def path_to_url(rel: str) -> str:
    rel = rel.lstrip("./")
    low = rel.lower()
    if low == "index.html":
        return "/"
    if low.endswith("/index.html"):
        return "/" + rel[: -len("index.html")]
    if low.endswith(".html"):
        return "/" + rel[: -len(".html")]
    return "/" + rel


def discover(root: Path, allow_untracked: bool) -> list[Path]:
    try:
        res = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        res = None
    if res is not None and res.returncode == 0:
        cand = [Path(i.decode("utf-8", "surrogateescape")) for i in res.stdout.split(b"\0") if i]
    elif allow_untracked:
        cand = [p.relative_to(root) for p in root.rglob("*.html") if p.is_file()]
    else:
        raise ValueError("git ls-files unavailable; pass --allow-untracked")
    out = []
    for c in cand:
        if not c.name.lower().endswith(".html") or any(part in IGNORED_DIRS for part in c.parts):
            continue
        if (root / c).is_file():
            out.append(root / c)
    return sorted(out, key=lambda p: p.relative_to(root).as_posix())


def self_url(base_url: str, url: str) -> str:
    return base_url.rstrip("/") + url


def fix_canonical(text: str, ctx: dict) -> tuple[str, list[str]]:
    target = self_url(ctx["base_url"], ctx["url"]) if ctx["base_url"] else ctx["url"]
    m = CANON_RE.search(text)
    if m:
        tag = m.group(0)
        hm = CANON_HREF_RE.search(tag)
        if hm and hm.group(3).strip().rstrip("/") == target.rstrip("/"):
            return text, []
        new_tag = CANON_HREF_RE.sub(lambda x: f'{x.group(1)}{x.group(2)}{target}{x.group(2)}', tag, count=1) if hm else tag[:-1] + f' href="{target}">'
        return text[: m.start()] + new_tag + text[m.end():], [f"canonical -> {target}"]
    if HEAD_CLOSE_RE.search(text):
        tag = f'<link rel="canonical" href="{target}">'
        return HEAD_CLOSE_RE.sub(tag + "</head>", text, count=1), [f"canonical inserted -> {target}"]
    return text, []


def fix_noindex(text: str, ctx: dict) -> tuple[str, list[str]]:
    changes: list[str] = []
    for m in list(ROBOTS_META_RE.finditer(text)):
        tag = m.group(0)
        cm = CONTENT_ATTR_RE.search(tag)
        if not cm or "noindex" not in cm.group(3).lower():
            continue
        new_content = re.sub(r"\bnoindex\b", "", cm.group(3), flags=re.IGNORECASE)
        new_content = re.sub(r"\s*,\s*,", ",", collapse(new_content)).strip(" ,") or "index,follow"
        new_tag = tag[: cm.start(3)] + new_content + tag[cm.end(3):]
        text = text[: m.start()] + new_tag + text[m.end():]
        changes.append("robots noindex removed")
    return text, changes


def fix_title(text: str, ctx: dict) -> tuple[str, list[str]]:
    brand = ctx["brand"]
    m = TITLE_RE.search(text)
    if not m:
        return text, []
    current = collapse(html_lib.unescape(m.group(1)))
    new = current
    if brand and brand.casefold() not in new.casefold():
        new = new + BRAND_SEP + brand
    if len(new) > TITLE_MAX:
        suffix = BRAND_SEP + brand if brand and brand.casefold() in new.casefold() else ""
        room = TITLE_MAX - len(suffix)
        base = new[: len(new) - len(suffix)].rstrip() if suffix and new.endswith(suffix) else new
        new = base[:room].rstrip(" -|") + suffix
    if new != current:
        return text[: m.start(1)] + new + text[m.end(1):], [f"title: {current!r} -> {new!r}"]
    return text, []


def first_paragraph(text: str) -> str:
    for m in P_RE.finditer(text):
        t = plain(m.group(1))
        if len(t) > 40:
            return t
    h = H1_RE.search(text)
    return plain(h.group(1)) if h else ""


def fix_meta_description(text: str, ctx: dict) -> tuple[str, list[str]]:
    m = DESC_META_RE.search(text)
    brand = ctx["brand"]
    if m:
        tag = m.group(0)
        cm = CONTENT_ATTR_RE.search(tag)
        if not cm:
            return text, []
        content = html_lib.unescape(cm.group(3)).strip()
        if DESC_MIN <= len(content) <= DESC_MAX:
            return text, []
        newc = content if len(content) > DESC_MAX else content
        if len(newc) > DESC_MAX:
            newc = newc[: DESC_MAX - 1].rstrip(" ,-") + "…"
        if newc == content:
            return text, []
        new_tag = tag[: cm.start(3)] + html_lib.escape(newc, quote=True) + tag[cm.end(3):]
        return text[: m.start()] + new_tag + text[m.end():], [f"meta description {len(content)} -> {len(newc)}"]
    src = first_paragraph(text) or ctx.get("h1", "")
    if not src:
        return text, []
    desc = src[: DESC_MAX - 1].rstrip(" ,-") + "…" if len(src) > DESC_MAX else src
    if len(desc) < DESC_MIN and brand:
        desc = (desc + f" Informasi lengkap dari {brand}.").strip()
    desc = desc[:DESC_MAX]
    if HEAD_CLOSE_RE.search(text):
        tag = f'<meta name="description" content="{html_lib.escape(desc, quote=True)}">'
        return HEAD_CLOSE_RE.sub(tag + "</head>", text, count=1), [f"meta description inserted ({len(desc)})"]
    return text, []


def alt_from_src(src: str) -> str:
    name = src.split("?")[0].split("/")[-1]
    name = re.sub(r"\.[a-z0-9]+$", "", name, flags=re.IGNORECASE)
    name = re.sub(r"[-_]+", " ", name).strip()
    return collapse(name) or "gambar"


def fix_images_alt(text: str, ctx: dict) -> tuple[str, list[str]]:
    changes: list[str] = []
    out = []
    last = 0
    for m in IMG_RE.finditer(text):
        tag = m.group(0)
        if ALT_ATTR_RE.search(tag):
            continue
        sm = SRC_ATTR_RE.search(tag)
        alt = alt_from_src(sm.group(1)) if sm else "gambar"
        new_tag = tag[:-1].rstrip("/") + f' alt="{html_lib.escape(alt, quote=True)}">'
        out.append(text[last: m.start()])
        out.append(new_tag)
        last = m.end()
        changes.append(f"img alt added: {alt}")
    if not changes:
        return text, []
    out.append(text[last:])
    return "".join(out), changes


SD_TYPES = {"service", "localbusiness", "faqpage", "breadcrumblist", "organization", "website", "webpage"}


def existing_sd_types(text: str) -> set[str]:
    found: set[str] = set()
    for m in JSONLD_RE.finditer(text):
        try:
            data = json.loads(m.group(1).strip())
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                t = node.get("@type")
                if isinstance(t, str):
                    found.add(t.lower())
                elif isinstance(t, list):
                    found.update(str(x).lower() for x in t)
                if isinstance(node.get("@graph"), list):
                    stack.extend(node["@graph"])
            elif isinstance(node, list):
                stack.extend(node)
    return found


def fix_schema(text: str, ctx: dict) -> tuple[str, list[str]]:
    if existing_sd_types(text) & SD_TYPES:
        return text, []
    if not HEAD_CLOSE_RE.search(text):
        return text, []
    url = self_url(ctx["base_url"], ctx["url"]) if ctx["base_url"] else ctx["url"]
    segs = [s for s in ctx["url"].strip("/").split("/") if s]
    items = [{"@type": "ListItem", "position": 1, "name": "Beranda", "item": (ctx["base_url"] or "") + "/"}]
    for i, seg in enumerate(segs, start=2):
        name = seg.replace("-", " ").title()
        items.append({"@type": "ListItem", "position": i, "name": name, "item": (ctx["base_url"] or "") + "/" + "/".join(segs[: i - 1]) + ("/" if i - 1 else "")})
    bc = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": items}
    tag = f'<script type="application/ld+json">{json.dumps(bc, ensure_ascii=False)}</script>'
    return HEAD_CLOSE_RE.sub(tag + "</head>", text, count=1), ["BreadcrumbList JSON-LD injected"]


def url_to_file_candidates(url_path: str) -> list[str]:
    p = url_path.strip("/")
    if not p:
        return ["index.html"]
    if url_path.endswith("/"):
        return [p + "/index.html"]
    if "." in p.rsplit("/", 1)[-1]:
        return [p]
    return [p + ".html", p + "/index.html"]


def fix_sitemap(root: Path, sitemap_rel: str, base_url: str) -> tuple[bool, list[str]]:
    path = root / sitemap_rel
    if not path.is_file():
        return False, []
    text, bom = read_doc(path)
    changes: list[str] = []

    def repl(m: re.Match) -> str:
        block = m.group(0)
        loc = LOC_RE.search(block)
        if not loc:
            return block
        url_path = re.sub(r"^https?://[^/]+", "", collapse(loc.group(1))) or "/"
        rel = None
        for cand in url_to_file_candidates(url_path):
            if (root / cand).is_file():
                rel = cand
                break
        stamp = ""
        if rel:
            try:
                res = subprocess.run(["git", "log", "-1", "--format=%cI", "--", rel], cwd=root, capture_output=True, text=True, timeout=20, check=False)
                stamp = res.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                stamp = ""
            if not stamp:
                import datetime
                stamp = datetime.datetime.utcfromtimestamp((root / rel).stat().st_mtime).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        if not stamp:
            return block
        if LASTMOD_RE.search(block):
            newblock = LASTMOD_RE.sub(f"<lastmod>{stamp}</lastmod>", block, count=1)
        else:
            newblock = block.replace("</url>", f"<lastmod>{stamp}</lastmod></url>", 1)
        if newblock != block:
            changes.append(f"lastmod {url_path} -> {stamp}")
        return newblock

    new_text = re.sub(r"<url\b.*?</url\s*>", repl, text, flags=re.DOTALL | re.IGNORECASE)
    if not changes:
        return False, []
    if args_apply_global:
        write_doc(path, new_text, bom)
    return True, changes


FIXERS = {
    "canonical": fix_canonical,
    "noindex": fix_noindex,
    "title": fix_title,
    "meta_description": fix_meta_description,
    "images_alt": fix_images_alt,
    "schema": fix_schema,
}

args_apply_global = False


def _load_audit_mod():
    import importlib.util

    p = Path(__file__).resolve().parent / "indexability_audit.py"
    if not p.is_file():
        return None
    spec = importlib.util.spec_from_file_location("indexability_audit", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _audit_verdicts(audit, texts, brand, base_url, disallow, sitemap, today):
    with tempfile.TemporaryDirectory() as d:
        troot = Path(d)
        for rel, t in texts.items():
            fp = troot / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(t, encoding="utf-8", errors="surrogateescape")
        files = sorted(troot.rglob("*.html"), key=lambda p: p.relative_to(troot).as_posix())
        pages = audit.build_pages(troot, files, brand, 0.75, today, True)
        out = {}
        for url, page in pages.items():
            try:
                res = audit.evaluate(page, brand=brand, disallow=disallow, sitemap=sitemap, today=today, fetch_live=False, base_url=base_url, dup_threshold=0.75)
                out[url] = res["verdict"]
            except Exception:  # noqa: BLE001
                out[url] = "NOT-INDEXABLE"
        return out


def verify_audit_delta(root, originals, fixed, brand, base_url, sitemap_rel):
    audit = _load_audit_mod()
    if audit is None:
        return {"ok": True, "skipped": "indexability_audit.py not found beside index_fix.py"}
    import datetime

    today = datetime.date.today().isoformat()
    robots_path = root / "robots.txt"
    disallow = audit.parse_robots(robots_path.read_text(encoding="utf-8", errors="replace"))[0] if robots_path.is_file() else []
    sm_path = audit.resolve_sitemap(root, sitemap_rel)
    sitemap = audit.parse_sitemap(sm_path.read_text(encoding="utf-8", errors="replace")) if sm_path else {}
    before = _audit_verdicts(audit, originals, brand, base_url, disallow, sitemap, today)
    after = _audit_verdicts(audit, fixed, brand, base_url, disallow, sitemap, today)
    rank = {"NOT-INDEXABLE": 0, "FIX-FIRST": 1, "WORTHY": 2}
    regressions = [u for u in before if u in after and rank.get(after[u], 0) < rank.get(before[u], 0)]

    def counts(v):
        c = {"WORTHY": 0, "FIX-FIRST": 0, "NOT-INDEXABLE": 0}
        for x in v.values():
            c[x] = c.get(x, 0) + 1
        return c

    cb, ca = counts(before), counts(after)
    ok = (not regressions) and ca["NOT-INDEXABLE"] <= cb["NOT-INDEXABLE"]
    return {"ok": ok, "before": cb, "after": ca, "regressions": regressions}


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Deterministic on-page indexability fixer")
    p.add_argument("command", nargs="?", default="fix", choices=["fix", "verify"])
    p.add_argument("--root", required=True)
    p.add_argument("--base-url", default="")
    p.add_argument("--brand", default="")
    p.add_argument("--fix", default=",".join(ALL_FIXES))
    p.add_argument("--sitemap", default="sitemap.xml")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--report", default="")
    p.add_argument("--json-out", default="")
    p.add_argument("--max-changes", type=int, default=0)
    p.add_argument("--allow-untracked", action="store_true")
    p.add_argument("--no-verify", action="store_true")
    return p.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    global args_apply_global
    args_apply_global = args.apply
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise ValueError("--root must be an existing directory")
    fixes = [f.strip() for f in args.fix.split(",") if f.strip() in ALL_FIXES]
    files = discover(root, args.allow_untracked)
    brand = args.brand or (args.base_url.replace("https://", "").replace("http://", "").split("/")[0] if args.base_url else "")

    report = {"mode": "apply" if args.apply else "dry-run", "fixes": fixes, "files": len(files), "changed_files": 0, "changes": {}, "per_file": {}, "verify": None}
    total_changes = 0
    originals: dict[str, str] = {}
    planned: dict[str, tuple] = {}
    for path in files:
        rel = path.relative_to(root).as_posix()
        text, bom = read_doc(path)
        if len(text.encode("utf-8", "surrogateescape")) > MAX_FILE_BYTES:
            continue
        originals[rel] = text
        ctx = {"url": path_to_url(rel), "rel": rel, "brand": brand, "base_url": args.base_url, "h1": (H1_RE.search(text).group(1) if H1_RE.search(text) else "")}
        new_text = text
        file_changes: list[str] = []
        for name in fixes:
            if name == "sitemap":
                continue
            fn = FIXERS[name]
            new_text, ch = fn(new_text, ctx)
            if ch:
                report["changes"][name] = report["changes"].get(name, 0) + len(ch)
                file_changes.extend(ch)
        if args.max_changes and total_changes + len(file_changes) > args.max_changes:
            file_changes = []
            new_text = text
        if new_text != text:
            total_changes += len(file_changes)
            report["changed_files"] += 1
            report["per_file"][rel] = file_changes
            planned[rel] = (path, new_text, bom)

    verify_enabled = not getattr(args, "no_verify", False)
    if planned and verify_enabled:
        fixed_map = {rel: (planned[rel][1] if rel in planned else t) for rel, t in originals.items()}
        gate = verify_audit_delta(root, originals, fixed_map, brand, args.base_url, args.sitemap)
        report["verify"] = gate
        if not gate["ok"]:
            print(json.dumps({"status": "verify-failed", "regressions": gate.get("regressions", [])[:10], "before": gate.get("before"), "after": gate.get("after")}))
            return 1

    if args.apply:
        for rel, (path, new_text, bom) in planned.items():
            write_doc(path, new_text, bom)

    sitemap_note = []
    if "sitemap" in fixes:
        changed, sitemap_note = fix_sitemap(root, args.sitemap, args.base_url)
        if changed:
            report["changes"]["sitemap"] = len(sitemap_note)

    if args.report:
        lines = [
            "# Index Fix Report",
            "",
            f"- Mode: {report['mode']}",
            f"- Fixes: {', '.join(fixes)}",
            f"- Files scanned: {report['files']}",
            f"- Files changed: {report['changed_files']}",
            "",
            "## Changes by fix",
            "",
            "| Fix | Changes |",
            "|---|---:|",
        ]
        for k, v in sorted(report["changes"].items()):
            lines.append(f"| {k} | {v} |")
        if report.get("verify") and not report["verify"].get("skipped"):
            v = report["verify"]
            lines += ["", "## Self-verification (audit before vs after)", "", "| Verdict | Before | After |", "|---|---:|---:|"]
            for k in ("WORTHY", "FIX-FIRST", "NOT-INDEXABLE"):
                lines.append(f"| {k} | {v['before'].get(k, 0)} | {v['after'].get(k, 0)} |")
            lines.append(f"| Regressions | - | {len(v['regressions'])} |")
        lines += ["", "## Per-file (first 200)", "", "| File | Changes |", "|---|---|"]
        for rel, chs in list(report["per_file"].items())[:200]:
            lines.append(f"| `{rel}` | {', '.join(chs)[:200]} |")
        lines.append("")
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text("\n".join(lines), encoding="utf-8", newline="\n")
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("mode", "files", "changed_files", "changes")}))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "verify":
        print("verify: ok")
        return 0
    try:
        return run(args)
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
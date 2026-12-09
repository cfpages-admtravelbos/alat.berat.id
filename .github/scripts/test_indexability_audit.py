import importlib.util
import json
import pathlib
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SOURCE_ENGINE = HERE.parent / "canonical" / "scripts" / "indexability_audit.py"
ENGINE = HERE / "indexability_audit.py" if (HERE / "indexability_audit.py").is_file() else SOURCE_ENGINE
spec = importlib.util.spec_from_file_location("indexability_audit", ENGINE)
ia = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ia)

TODAY = "2026-12-08"


def page_html(title, *, canonical="", robots="", desc="", jsonld="", imgs=("<img src=\"a.png\" alt=\"a\">",), h1="Heading", body="", links=()):
    parts = [f"<html><head><title>{title}</title>"]
    if robots:
        parts.append(f'<meta name="robots" content="{robots}">')
    if desc:
        parts.append(f'<meta name="description" content="{desc}">')
    if canonical:
        parts.append(f'<link rel="canonical" href="{canonical}">')
    parts.append("</head><body>")
    parts.append(f"<h1>{h1}</h1>")
    for l in links:
        parts.append(f'<a href="{l}">l</a>')
    parts.append(body or ("word " * 320))
    parts.extend(imgs)
    if jsonld:
        parts.append(f'<script type="application/ld+json">{jsonld}</script>')
    parts.append("</body></html>")
    return "".join(parts)


class HelpersTest(unittest.TestCase):
    def test_norm_url_path(self):
        self.assertEqual(ia.norm_url_path("https://kaca.co.id/pasang-kaca-surabaya?x=1#y"), "/pasang-kaca-surabaya")
        self.assertEqual(ia.norm_url_path("//other"), "")
        self.assertEqual(ia.norm_url_path("a/b"), "")
        self.assertEqual(ia.norm_url_path("/a//b/"), "/a/b/")

    def test_path_to_url_and_candidates(self):
        self.assertEqual(ia.path_to_url("index.html"), "/")
        self.assertEqual(ia.path_to_url("about.html"), "/about")
        self.assertEqual(ia.path_to_url("blog/index.html"), "/blog/")
        self.assertEqual(ia.path_to_url("blog/post.html"), "/blog/post")
        self.assertIn("about.html", ia.url_to_candidates("/about"))
        self.assertIn("blog/index.html", ia.url_to_candidates("/blog/"))
        self.assertIn("index.html", ia.url_to_candidates("/"))

    def test_resolve_href(self):
        self.assertEqual(ia.resolve_href("/pasang-kaca-surabaya", "/tentang"), "/tentang")
        self.assertEqual(ia.resolve_href("/blog/post", "../about"), "/about")
        self.assertEqual(ia.resolve_href("/", "mailto:x@y.z"), "")
        self.assertEqual(ia.resolve_href("/", "https://external.example/x"), "")

    def test_robots_and_sitemap(self):
        disallow, sitemap = ia.parse_robots("User-agent: *\nDisallow: /admin\nSitemap: https://kaca.co.id/sitemap.xml\n")
        self.assertEqual(disallow, ["/admin"])
        self.assertEqual(sitemap, "https://kaca.co.id/sitemap.xml")
        self.assertTrue(ia.robots_blocks(disallow, "/admin/x"))
        self.assertFalse(ia.robots_blocks(disallow, "/pasang-kaca-surabaya"))
        sm = ia.parse_sitemap("<urlset><url><loc>https://kaca.co.id/about</loc><lastmod>2026-12-01</lastmod></url></urlset>")
        self.assertEqual(sm.get("/about"), "2026-12-01")

    def test_shingles_and_jaccard(self):
        a = ia.shingles("alpha beta gamma delta epsilon zeta")
        b = ia.shingles("alpha beta gamma delta epsilon zeta")
        c = ia.shingles("completely different tokens here now today")
        self.assertAlmostEqual(ia.jaccard(a, b), 1.0)
        self.assertLess(ia.jaccard(a, c), 0.2)

    def test_resolve_sitemap_autodetect(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / "sitemap-complete.xml").write_text("<urlset></urlset>", encoding="utf-8")
            found = ia.resolve_sitemap(root, "sitemap.xml")
            self.assertIsNotNone(found)
            self.assertEqual(found.name, "sitemap-complete.xml")
        with tempfile.TemporaryDirectory() as d2:
            self.assertIsNone(ia.resolve_sitemap(pathlib.Path(d2), "sitemap.xml"))


class ParserTest(unittest.TestCase):
    def test_extracts_signals(self):
        doc = page_html(
            "Pasang Kaca Surabaya - Kaca.co.id",
            canonical="https://kaca.co.id/pasang-kaca-surabaya",
            robots="index,follow",
            desc="x" * 90,
            jsonld=json.dumps({"@context": "https://schema.org", "@type": "Service", "name": "kaca"}),
            imgs=('<img src="a.png" alt="">', "<img src=\"b.png\">"),
            links=("/", "/tentang"),
        )
        p = ia.PageParser()
        p.feed(doc)
        p.close()
        self.assertEqual(p.title, "Pasang Kaca Surabaya - Kaca.co.id")
        self.assertEqual(p.meta_robots, "index,follow")
        self.assertEqual(p.canonical, "https://kaca.co.id/pasang-kaca-surabaya")
        self.assertIn("service", p.jsonld_types)
        self.assertEqual(p.images, [True, False])
        self.assertGreaterEqual(p.word_count, 300)


class GraphAndEvalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def site(self):
        self.write("index.html", page_html("Kaca.co.id - Utama", canonical="https://kaca.co.id/", links=("/pasang-kaca-surabaya", "/tentang")))
        self.write("about.html", page_html("Tentang Kaca.co.id - Profil", canonical="https://kaca.co.id/tentang", links=("/",)))
        self.write("pasang-kaca-surabaya.html", page_html("Pasang Kaca Surabaya - Kaca.co.id", canonical="https://kaca.co.id/pasang-kaca-surabaya", links=("/",)))
        self.write("sitemap.xml", "<urlset><url><loc>https://kaca.co.id/</loc><lastmod>2026-12-01</lastmod></url></urlset>")
        self.write("robots.txt", "User-agent: *\nSitemap: https://kaca.co.id/sitemap.xml\n")

    def test_link_graph_indegree_and_depth(self):
        self.site()
        files = ia.discover_html_files(self.root, allow_untracked=True)
        pages = ia.build_pages(self.root, files, "kaca.co.id", 0.75, TODAY, True)
        self.assertGreaterEqual(pages["/pasang-kaca-surabaya"]["indegree"], 1)
        self.assertEqual(pages["/"]["depth"], 0)
        self.assertEqual(pages["/pasang-kaca-surabaya"]["depth"], 1)

    def test_noindex_is_hard_fail(self):
        page = {"url": "/x", "meta_robots": "noindex", "canonical": "https://kaca.co.id/x", "title": "Pasang Kaca Surabaya - Kaca.co.id", "meta_desc": "d" * 90, "jsonld": ["service"], "images_missing_alt": 0, "images_total": 1, "word_count": 400, "indegree": 2, "depth": 1, "dup_ratio": 0.0, "dup_partner": "", "hreflang": [], "text": "ok", "title_dupe": False}
        res = ia.evaluate(page, brand="kaca.co.id", disallow=[], sitemap={"/x": "2026-12-01"}, today=TODAY, fetch_live=False, base_url="https://kaca.co.id", dup_threshold=0.75)
        self.assertEqual(res["verdict"], ia.VERDICT_BLOCKED)
        self.assertIn("robots_meta", res["failing"])

    def test_canonical_mismatch_hard_fail_and_worthy_clean(self):
        base = {"url": "/x", "meta_robots": "", "canonical": "https://kaca.co.id/y", "title": "Pasang Kaca Surabaya - Kaca.co.id", "meta_desc": "d" * 90, "jsonld": ["service"], "images_missing_alt": 0, "images_total": 1, "word_count": 400, "indegree": 2, "depth": 1, "dup_ratio": 0.2, "dup_partner": "/z", "hreflang": [], "text": "ok", "title_dupe": False}
        bad = ia.evaluate(dict(base), brand="kaca.co.id", disallow=[], sitemap={"/x": "2026-12-01"}, today=TODAY, fetch_live=False, base_url="https://kaca.co.id", dup_threshold=0.75)
        self.assertIn("canonical", bad["failing"])
        good_page = dict(base, canonical="https://kaca.co.id/x")
        good = ia.evaluate(good_page, brand="kaca.co.id", disallow=[], sitemap={"/x": "2026-12-01"}, today=TODAY, fetch_live=False, base_url="https://kaca.co.id", dup_threshold=0.75)
        self.assertEqual(good["verdict"], ia.VERDICT_WORTHY)

    def test_near_duplicate_blocks(self):
        page = {"url": "/a", "meta_robots": "", "canonical": "https://kaca.co.id/a", "title": "Pasang Kaca A - Kaca.co.id", "meta_desc": "d" * 90, "jsonld": ["service"], "images_missing_alt": 0, "images_total": 1, "word_count": 400, "indegree": 2, "depth": 1, "dup_ratio": 0.95, "dup_partner": "/b", "hreflang": [], "text": "ok", "title_dupe": False}
        res = ia.evaluate(page, brand="kaca.co.id", disallow=[], sitemap={"/a": "2026-12-01"}, today=TODAY, fetch_live=False, base_url="https://kaca.co.id", dup_threshold=0.75)
        self.assertIn("near_duplicate", res["failing"])
        self.assertEqual(res["verdict"], ia.VERDICT_BLOCKED)

    def test_write_idempotent(self):
        out = self.root / "reports" / "x.md"
        self.assertTrue(ia.write_if_changed(out, "a\n"))
        self.assertFalse(ia.write_if_changed(out, "a\n"))
        self.assertTrue(ia.write_if_changed(out, "b\n"))

    def test_run_end_to_end(self):
        self.site()
        worthy = self.root / "worthy.json"
        report = self.root / "reports" / "indexability.md"
        csv_out = self.root / "reports" / "indexability.csv"
        rc = ia.main([
            "audit", "--root", str(self.root), "--base-url", "https://kaca.co.id",
            "--worthy-out", str(worthy), "--report", str(report), "--csv", str(csv_out),
            "--today", TODAY, "--allow-untracked",
        ])
        self.assertEqual(rc, 0)
        data = json.loads(worthy.read_text(encoding="utf-8"))
        self.assertIsInstance(data["urls"], list)
        self.assertIn("# Indexability Audit", report.read_text(encoding="utf-8"))

    def test_csv_uses_lf_only(self):
        self.site()
        csv_out = self.root / "reports" / "indexability.csv"
        rc = ia.main(["audit", "--root", str(self.root), "--base-url", "https://kaca.co.id", "--csv", str(csv_out), "--today", TODAY, "--allow-untracked"])
        self.assertEqual(rc, 0)
        raw = csv_out.read_bytes()
        self.assertNotIn(b"\r", raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
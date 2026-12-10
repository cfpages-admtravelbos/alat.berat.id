import importlib.util
import json
import pathlib
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SOURCE = HERE.parent / "canonical" / "scripts" / "index_fix.py"
ENGINE = HERE / "index_fix.py" if (HERE / "index_fix.py").is_file() else SOURCE
spec = importlib.util.spec_from_file_location("index_fix", ENGINE)
fx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fx)

CTX = {"url": "/layanan/pasang-kaca", "rel": "layanan/pasang-kaca.html", "brand": "Kaca.co.id", "base_url": "https://kaca.co.id", "h1": "Pasang Kaca"}


def doc(head="", body="<h1>Pasang Kaca</h1><p>" + ("kata " * 60) + "</p>"):
    return f"<html><head>{head}</head><body>{body}</body></html>"


class CanonicalTest(unittest.TestCase):
    def test_replaces_wrong(self):
        text = doc('<link rel="canonical" href="https://other.example/x">')
        out, ch = fx.fix_canonical(text, CTX)
        self.assertIn('href="https://kaca.co.id/layanan/pasang-kaca"', out)
        self.assertTrue(ch)

    def test_inserts_missing(self):
        out, ch = fx.fix_canonical(doc(), CTX)
        self.assertIn('<link rel="canonical" href="https://kaca.co.id/layanan/pasang-kaca">', out)
        self.assertTrue(ch)

    def test_noop_when_self(self):
        text = doc('<link rel="canonical" href="https://kaca.co.id/layanan/pasang-kaca">')
        out, ch = fx.fix_canonical(text, CTX)
        self.assertEqual(ch, [])


class NoindexTest(unittest.TestCase):
    def test_strips_noindex(self):
        text = doc('<meta name="robots" content="noindex, follow">')
        out, ch = fx.fix_noindex(text, CTX)
        self.assertNotIn("noindex", out.lower())
        self.assertTrue(ch)

    def test_keeps_index(self):
        text = doc('<meta name="robots" content="index,follow">')
        out, ch = fx.fix_noindex(text, CTX)
        self.assertEqual(ch, [])


class TitleTest(unittest.TestCase):
    def test_appends_brand(self):
        out, ch = fx.fix_title(doc("<title>Pasang Kaca Murah</title>"), CTX)
        self.assertIn("Kaca.co.id", out)
        self.assertTrue(ch)

    def test_clamps_length(self):
        long = "A" * 80
        out, ch = fx.fix_title(doc(f"<title>{long}</title>"), CTX)
        title = fx.TITLE_RE.search(out).group(1)
        self.assertLessEqual(len(title), 60)

    def test_noop_with_brand_and_ok_len(self):
        out, ch = fx.fix_title(doc("<title>Pasang Kaca - Kaca.co.id</title>"), CTX)
        self.assertEqual(ch, [])


class DescTest(unittest.TestCase):
    def test_truncates_long(self):
        text = doc('<meta name="description" content="' + "x" * 200 + '">')
        out, ch = fx.fix_meta_description(text, CTX)
        self.assertTrue(ch)

    def test_inserts_missing(self):
        out, ch = fx.fix_meta_description(doc(), CTX)
        self.assertIn('name="description"', out)
        self.assertTrue(ch)


class ImgAltTest(unittest.TestCase):
    def test_adds_missing_alt(self):
        out, ch = fx.fix_images_alt(doc(body='<img src="/img/pasang-kaca-surabaya.jpg">'), CTX)
        self.assertIn('alt="pasang kaca surabaya"', out)
        self.assertTrue(ch)

    def test_keeps_existing(self):
        out, ch = fx.fix_images_alt(doc(body='<img src="a.jpg" alt="ok">'), CTX)
        self.assertEqual(ch, [])


class SchemaTest(unittest.TestCase):
    def test_injects_breadcrumb_when_none(self):
        out, ch = fx.fix_schema(doc(), CTX)
        self.assertIn("BreadcrumbList", out)
        self.assertTrue(ch)

    def test_noop_when_service(self):
        sd = '<script type="application/ld+json">{"@type":"Service","name":"x"}</script>'
        out, ch = fx.fix_schema(doc(sd), CTX)
        self.assertEqual(ch, [])


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text, bom=False, crlf=False):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        data = text.replace("\n", "\r\n" if crlf else "\n").encode("utf-8")
        if bom:
            data = b"\xef\xbb\xbf" + data
        p.write_bytes(data)
        return p

    def test_apply_preserves_bom_crlf_and_is_idempotent(self):
        text = doc('<link rel="canonical" href="https://x/y">', '<h1>H</h1><img src="/a/b.png"><p>' + ("kata " * 60) + "</p>")
        text = text.replace("><", ">\n<")
        page = self.write("index.html", text, bom=True, crlf=True)
        rc = fx.main(["fix", "--root", str(self.root), "--base-url", "https://kaca.co.id", "--fix", "canonical,images_alt,meta_description", "--apply", "--allow-untracked"])
        self.assertEqual(rc, 0)
        raw = page.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", raw)
        self.assertIn('alt="b"', raw.decode("utf-8-sig"))
        # idempotent second pass
        cap = {}
        rc2 = fx.main(["fix", "--root", str(self.root), "--base-url", "https://kaca.co.id", "--fix", "canonical,images_alt,meta_description", "--apply", "--allow-untracked", "--json-out", str(self.root / "r.json")])
        self.assertEqual(rc2, 0)
        report = json.loads((self.root / "r.json").read_text(encoding="utf-8"))
        self.assertEqual(report["changed_files"], 0)

    def test_sitemap_lastmod_refreshed_on_apply(self):
        self.write("index.html", doc())
        self.write("sitemap.xml", '<?xml version="1.0"?><urlset><url><loc>https://kaca.co.id/</loc><lastmod>2020-01-01</lastmod></url></urlset>')
        rc = fx.main(["fix", "--root", str(self.root), "--base-url", "https://kaca.co.id", "--fix", "sitemap", "--apply", "--allow-untracked"])
        self.assertEqual(rc, 0)
        xml = (self.root / "sitemap.xml").read_text(encoding="utf-8")
        self.assertNotIn("2020-01-01", xml)


class GateTest(unittest.TestCase):
    def test_gate_flags_regression(self):
        with tempfile.TemporaryDirectory() as d:
            orig = {"index.html": doc('<link rel="canonical" href="https://kaca.co.id/">')}
            fixed = {"index.html": doc('<meta name="robots" content="noindex"><link rel="canonical" href="https://kaca.co.id/">')}
            res = fx.verify_audit_delta(pathlib.Path(d), orig, fixed, "Kaca.co.id", "https://kaca.co.id", "sitemap.xml")
        self.assertFalse(res["ok"])
        self.assertTrue(res["regressions"])

    def test_gate_passes_when_blocked_drops(self):
        with tempfile.TemporaryDirectory() as d:
            orig = {"index.html": doc('<meta name="robots" content="noindex">')}
            fixed = {"index.html": doc()}
            res = fx.verify_audit_delta(pathlib.Path(d), orig, fixed, "Kaca.co.id", "https://kaca.co.id", "sitemap.xml")
        self.assertTrue(res["ok"])
        self.assertLessEqual(res["after"]["NOT-INDEXABLE"], res["before"]["NOT-INDEXABLE"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
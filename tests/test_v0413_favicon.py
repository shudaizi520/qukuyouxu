import pathlib
import re
import sys
import unittest
from urllib.parse import unquote_to_bytes
from xml.etree import ElementTree


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from helper.page_version import render_versioned_html, static_asset_version


class FaviconV0413Tests(unittest.TestCase):
    def test_all_pages_share_the_same_icon_at_startup_login_and_in_navigation(self):
        static = ROOT / "src" / "helper" / "static"
        icon = (static / "qukuyouxu.svg").read_bytes()
        root = ElementTree.fromstring(icon)
        self.assertTrue(root.get("viewBox"))
        self.assertFalse(root.findall(".//{*}text"))
        version = static_asset_version(static, "qukuyouxu.svg", "test")
        for page in static.glob("*.html"):
            with self.subTest(page=page.name):
                rendered = render_versioned_html(page.read_text(encoding="utf-8"), "test", static_root=static)
                self.assertEqual(1, rendered.count('rel="icon"'))
                self.assertIn('type="image/svg+xml"', rendered)
                data = re.search(r'href="data:image/svg\+xml,([^"]+)"', rendered)
                self.assertEqual(icon, unquote_to_bytes(data[1]))
                marks = re.findall(r'<img\b[^>]*class="(?:boot|brand)-mark"[^>]*>', rendered)
                self.assertEqual(3, len(marks))
                for mark in marks:
                    self.assertIn(f'src="/static/qukuyouxu.svg?v={version}"', mark)
                    self.assertIn('alt=""', mark)

    def test_rendering_an_existing_favicon_does_not_duplicate_it(self):
        source = (
            '<html><head><link rel="icon" type="image/png" href="/old.png"></head>'
            '<body><small id="version">old</small></body></html>'
        )

        rendered = render_versioned_html(source, "0.4.13")

        self.assertEqual(1, rendered.count('rel="icon"'))
        self.assertIn('href="/old.png"', rendered)

    def test_existing_icon_rel_accepts_legal_spacing_quotes_and_tokens(self):
        variants = (
            '<link rel = "icon" href="/old.png">',
            "<link rel='icon' href='/old.png'>",
            '<link rel=icon href=/old.png>',
            '<link rel="shortcut icon" href="/old.png">',
        )
        for link in variants:
            with self.subTest(link=link):
                source = (
                    f'<html><head>{link}</head>'
                    '<body><small id="version">old</small></body></html>'
                )
                rendered = render_versioned_html(source, "0.4.13")
                self.assertEqual(
                    source.replace(">old</small>", ">v0.4.13</small>"), rendered
                )

    def test_apple_touch_icon_does_not_replace_the_browser_favicon(self):
        source = (
            '<html><head><link rel="apple-touch-icon" href="/touch.png"></head>'
            '<body><small id="version">old</small></body></html>'
        )

        rendered = render_versioned_html(source, "0.4.13")

        self.assertIn('rel="apple-touch-icon"', rendered)
        self.assertEqual(1, rendered.count('rel="icon"'))


if __name__ == "__main__":
    unittest.main()

"""Offline release assets: byte integrity, complete font paths and QR privacy."""
import hashlib
import json
from pathlib import Path
import re
import unittest

from flask import Flask, render_template

ROOT = Path(__file__).resolve().parents[1]


class LocalStaticAssetsTests(unittest.TestCase):
    def test_font_release_integrity_and_license_are_preserved(self):
        vendor = ROOT / "static/vendor/fontawesome"
        manifest = json.loads((vendor / "provenance.json").read_text(encoding="utf-8"))
        self.assertEqual("6.4.2", manifest["release"])
        self.assertEqual("f0c25837a3fe0e03783b939559e088abcbfb3c4b", manifest["commit"])
        self.assertEqual(10, len(manifest["sha256"]))
        for relative, expected in manifest["sha256"].items():
            self.assertEqual(expected, hashlib.sha256((vendor / relative).read_bytes()).hexdigest(), relative)
        notice = (vendor / "LICENSE.txt").read_text(encoding="utf-8")
        for required in ("Copyright (c) 2023 Fonticons", "SIL OPEN FONT LICENSE", "# Code: MIT", "# Icons: CC BY 4.0"):
            self.assertIn(required, notice)

    def test_every_font_css_reference_is_local_and_http_accessible(self):
        css = ROOT / "static/vendor/fontawesome/css/all.min.css"
        references = re.findall(r'url\(([^)]+)\)', css.read_text(encoding="utf-8"))
        self.assertEqual(8, len(set(references)))
        client = Flask(__name__, static_folder=str(ROOT / "static"), static_url_path="/static").test_client()
        for reference in references:
            self.assertTrue(reference.startswith("../webfonts/"), reference)
            file = (css.parent / reference).resolve()
            response = client.get("/static/" + file.relative_to(ROOT / "static").as_posix())
            self.addCleanup(response.close)
            self.assertEqual(200, response.status_code, reference)
            self.assertEqual(file.read_bytes(), response.data)

    def test_no_builtin_template_requires_remote_scripts_or_styles(self):
        files = [*(ROOT / "templates").rglob("*.html"), *(ROOT / "themes").rglob("*.html")]
        for file in files:
            source = file.read_text(encoding="utf-8")
            self.assertNotRegex(source, r'<script\b[^>]*\bsrc=["\'](?:https?:)?//', str(file))
            self.assertNotRegex(source, r'<link\b[^>]*href=["\'](?:https?:)?//[^>]*\.css', str(file))

    def test_all_main_themes_load_local_qr_before_interactions(self):
        for theme, template, script in (("classic", "index.html", "index.js"),
                                        ("aurora", "search.html", "theme_aurora.js"),
                                        ("cinema", "search.html", "search.js")):
            source = (ROOT / "themes" / theme / "templates" / template).read_text(encoding="utf-8")
            self.assertLess(source.index('{% include "_local_qr.html" %}'), source.index("js/" + script))
            javascript = (ROOT / "themes" / theme / "static/js" / script).read_text(encoding="utf-8")
            self.assertIn("window.PanLocalQr.toDataURL", javascript)
            self.assertNotIn("api.qrserver.com", javascript)
        shared = (ROOT / "templates/_local_qr.html").read_text(encoding="utf-8")
        self.assertIn("vendor/qrcode-generator/qrcode.js", shared)
        self.assertIn("js/local_qr.js", shared)

    def test_agent_report_controls_load_the_existing_local_icon_font(self):
        app = Flask(__name__, template_folder=str(ROOT / "templates"),
                    static_folder=str(ROOT / "static"), static_url_path="/static")
        with app.test_request_context():
            for enabled in (False, True):
                html = render_template("distribution/reports.html", is_admin=False, site_name="isolated",
                                       export_enabled=enabled, export_owner="isolated", export_csrf="c"*64)
                self.assertIn('/static/vendor/fontawesome/css/all.min.css', html)
                self.assertLess(html.index('/static/vendor/fontawesome/css/all.min.css'), html.index('/static/js/distribution_reports.js'))

"""Regression checks use synthetic products and routed pages, never live listings."""

from datetime import date
from io import BytesIO
import json
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from run_selection import Parameters, make_workbook, months_before, select_products, write_report
from lazada import LIST_SCRIPT, collect, parse_sales


def product(item_id=1001, **overrides):
    item = {
        "id": str(item_id), "title": "测试数据 · 虚构百褶裙",
        "url": f"https://www.lazada.com.my/products/test-i{item_id}-s1.html",
        "image_url": None, "price": 39.9, "rating": 4.5,
        "sales": {"raw": "101 sold", "value": 101, "kind": "exact", "period": "未注明"},
        "listed_at": "2026-06-02", "collected_at": "2026-12-02T10:00:00+08:00",
        "evidence": {"listed_at": "合成测试字段"},
    }
    item.update(overrides)
    return item


def report_for(products):
    params = Parameters(keyword="百褶裙")
    selected, stats = select_products(products, params, date(2026, 12, 2))
    return {
        "generated_at": "2026-12-02T10:00:00+08:00", "data_kind": "sample",
        "data_label": "测试数据 · 虚构商品，仅验证功能",
        "params": vars(params), "collection": {"status": "imported", "pages": 0, "message": "合成测试数据"},
        "products": selected, "stats": stats,
    }


class SelectionTests(unittest.TestCase):
    def test_defaults_and_invalid_parameters(self):
        params = Parameters.from_dict({"keyword": "百褶裙"})
        self.assertEqual((params.min_rating, params.sales_gt, params.listed_within_months, params.max_results), (4.5, 100, 6, 100))
        for data in ({}, {"keyword": " "}, {"keyword": "x", "site": "CN"},
                     {"keyword": "x", "max_results": True}, {"keyword": "x", "min_rating": 6},
                     {"keyword": "x", "sales_gt": float("nan")},
                     {"keyword": "x", "min_price": 20, "max_price": 10},
                     {"keyword": "x", "unknown": 1}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                Parameters.from_dict(data)

    def test_strict_sales_and_inclusive_rating(self):
        items = [product(), product(1002, rating=4.49),
                 product(1003, sales={"raw": "100 sold", "value": 100, "kind": "exact"}),
                 product(1004, sales={"raw": "100+ sold", "value": 100, "kind": "lower_bound"}),
                 product(1005, sales={"raw": "200+ sold", "value": 200, "kind": "lower_bound"})]
        selected, stats = select_products(items, Parameters(keyword="x"), date(2026, 12, 2))
        self.assertEqual([item["id"] for item in selected], ["1001", "1005"])
        self.assertEqual(stats["excluded"], {"rating": 1, "sales": 1, "sales_uncertain": 1})

    def test_calendar_months_missing_and_future_dates(self):
        self.assertEqual(months_before(date(2024, 8, 31), 6), date(2024, 2, 29))
        items = [product(), product(1002, listed_at="2026-06-01"),
                 product(1003, listed_at=None), product(1004, listed_at="2026-12-03"),
                 product(1005, listed_at="invalid")]
        selected, stats = select_products(items, Parameters(keyword="x"), date(2026, 12, 2))
        self.assertEqual(len(selected), 1)
        self.assertEqual(stats["excluded"], {"listed_at": 2, "missing_listed_at": 2})
        relaxed, _ = select_products(items, Parameters(keyword="x", listed_within_months=None), date(2026, 12, 2))
        self.assertEqual(len(relaxed), 5)

    def test_deduplication_limit_and_untrusted_urls(self):
        items = [product(), product(url=product()["url"] + "?tracking=one"), product(1002), product(1003),
                 product(1004, url="javascript:alert(1)"),
                 product(1005, url="https://www.lazada.com.my.evil.invalid/products/a.html"),
                 product(1006, url="https://user:password@www.lazada.com.my/products/a.html")]
        selected, stats = select_products(items, Parameters(keyword="x", max_results=2), date(2026, 12, 2))
        self.assertEqual(len(selected), 2)
        self.assertEqual(stats["eligible"], 3)
        self.assertEqual(stats["excluded"], {"duplicate": 1, "invalid_product": 3})

    def test_price_filters_and_missing_fields(self):
        items = [product(), product(1002, price=None), product(1003, price=10), product(1004, rating=None)]
        selected, stats = select_products(items, Parameters(keyword="x", min_price=30, max_price=40), date(2026, 12, 2))
        self.assertEqual(len(selected), 1)
        self.assertEqual(stats["excluded"], {"missing_price": 1, "price": 1, "missing_rating": 1})

    def test_sales_parser_preserves_uncertainty(self):
        self.assertEqual(parse_sales("1,201 sold")["value"], 1201)
        self.assertEqual(parse_sales("100+ sold")["kind"], "lower_bound")
        self.assertEqual(parse_sales("1.2K sold")["kind"], "approximate")
        self.assertEqual(parse_sales("1K+ sold")["value"], 1000)
        self.assertEqual(parse_sales("100 sold in 30 days")["kind"], "unknown")

    def test_workbook_strings_are_literal_and_links_survive(self):
        from openpyxl import load_workbook
        report = report_for([product(title='=HYPERLINK("https://evil.invalid")\x00')])
        workbook = load_workbook(BytesIO(make_workbook(report)))
        self.assertEqual(workbook["商品"]["A2"].data_type, "s")
        self.assertEqual(workbook["商品"]["G2"].hyperlink.target, product()["url"])
        self.assertIn("测试数据", workbook["任务信息"]["B2"].value)
        self.assertNotIn("\x00", workbook["商品"]["A2"].value)

    def test_template_preserves_placeholder_text_in_product_titles(self):
        title = "__WORKBOOK_BASE64__ __REPORT_JSON__"
        with tempfile.TemporaryDirectory() as temp:
            output = write_report(report_for([product(title=title)]), temp)
            html = (output / "report.html").read_text(encoding="utf-8")
            payload = html.split('id="report-data">', 1)[1].split('</script>', 1)[0]
            self.assertEqual(json.loads(payload)["products"][0]["title"], title)

    def test_cli_import_creates_independent_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "params.json").write_text(json.dumps({"keyword": "百褶裙"}), encoding="utf-8")
            # A recent date keeps the CLI test meaningful when executed in a future month.
            from run_selection import MY_TIME
            from datetime import datetime
            current = datetime.now(MY_TIME).date().isoformat()
            (root / "input.json").write_text(json.dumps({"data_kind": "sample", "products": [product(listed_at=current)]}), encoding="utf-8")
            command = [sys.executable, str(ROOT / "scripts/run_selection.py"), "--params", str(root / "params.json"),
                       "--input-json", str(root / "input.json"), "--output-dir", str(root / "outputs")]
            first = subprocess.run(command, check=True, capture_output=True, text=True)
            second = subprocess.run(command, check=True, capture_output=True, text=True)
            first_data, second_data = json.loads(first.stdout), json.loads(second.stdout)
            self.assertEqual(first_data["stats"]["returned"], 1)
            self.assertNotEqual(first_data["html"], second_data["html"])
            self.assertTrue(Path(first_data["excel"]).read_bytes().startswith(b"PK"))


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.runtime = sync_playwright().start()
        cls.executable = shutil.which("chromium") or shutil.which("google-chrome")
        options = {"executable_path": cls.executable} if cls.executable else {}
        cls.browser = cls.runtime.chromium.launch(headless=True, **options)
        cls.documents = tempfile.TemporaryDirectory()
        handler = partial(SimpleHTTPRequestHandler, directory=cls.documents.name)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.server_thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join()
        cls.documents.cleanup()
        cls.browser.close()
        cls.runtime.stop()

    def open_report(self, page, output):
        relative = (output / "report.html").relative_to(self.documents.name).as_posix()
        page.goto(f"http://127.0.0.1:{self.server.server_port}/{relative}")

    def test_html_mobile_search_sort_download_and_script_injection(self):
        from openpyxl import load_workbook
        malicious = '</script><script>window.injected=true</script>'
        report = report_for([product(title=malicious, price=60), product(1002, title="测试数据 · Blue skirt", price=20)])
        with tempfile.TemporaryDirectory(dir=self.documents.name) as temp:
            output = write_report(report, temp)
            page = self.browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            self.open_report(page, output)
            self.assertEqual(page.locator("article").count(), 2)
            self.assertIn("测试数据", page.locator("#notice").inner_text())
            self.assertFalse(page.evaluate("Boolean(window.injected)"))
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            page.locator("#sort").select_option("price")
            self.assertIn("Blue skirt", page.locator("article").first.inner_text())
            page.locator("#search").fill("blue")
            self.assertEqual(page.locator("article").count(), 1)
            self.assertEqual(page.locator(".product-link").get_attribute("href"), product(1002)["url"])
            with page.expect_download() as pending:
                page.locator("#export").click()
            download = Path(pending.value.path()).read_bytes()
            self.assertEqual(download, (output / "products.xlsx").read_bytes())
            workbook = load_workbook(BytesIO(download))
            self.assertEqual(workbook["商品"].max_row, 3)
            page.locator("#search").fill("no-matching-product")
            self.assertTrue(page.locator("#empty").is_visible())
            self.assertEqual(errors, [])
            page.close()

    def test_empty_report_can_export(self):
        with tempfile.TemporaryDirectory(dir=self.documents.name) as temp:
            output = write_report(report_for([]), temp)
            page = self.browser.new_page()
            self.open_report(page, output)
            self.assertTrue(page.locator("#empty").is_visible())
            with page.expect_download() as pending:
                page.locator("#export").click()
            self.assertGreater(Path(pending.value.path()).stat().st_size, 0)
            page.close()

    def test_dom_fallback_reads_only_product_cards(self):
        page = self.browser.new_page()
        page.set_content('<div data-item-id="1"><a href="https://www.lazada.com.my/products/test-i1001-s1.html">Test skirt</a><span>300 sold</span></div>')
        listing = page.evaluate(LIST_SCRIPT)
        self.assertEqual(listing["kind"], "dom")
        self.assertIn("300 sold", listing["items"][0]["cardText"])
        page.close()


class CollectorTests(unittest.TestCase):
    def run_collector(self, blocked=False):
        from playwright.sync_api import Browser
        original = Browser.new_context
        requests = []

        def route_request(route):
            requests.append(route.request.url)
            if blocked:
                route.fulfill(status=403, body="Access denied")
                return
            url = urlsplit(route.request.url)
            if url.path.startswith("/catalog/"):
                index = int(parse_qs(url.query)["page"][0])
                item_id = 1000 + index
                items = [{"itemId": str(item_id), "name": "合成测试商品",
                          "productUrl": product(item_id)["url"], "ratingScore": 4.8,
                          "price": "RM 39.90", "itemSoldCntShow": "201 sold"}]
                body = '<script>window.pageData=' + json.dumps({"mods": {"listItems": items}}) + '</script>'
            else:
                body = '<script type="application/ld+json">' + json.dumps({"@type": "Product", "url": route.request.url, "datePublished": "2026-10-12"}) + '</script>'
            route.fulfill(status=200, content_type="text/html", body=body)

        def new_context(browser, *args, **kwargs):
            context = original(browser, *args, **kwargs)
            context.route("https://www.lazada.com.my/**", route_request)
            return context

        options = SimpleNamespace(browser_path=shutil.which("chromium"), headed=False,
                                  profile_dir=None, login=False, max_pages=3, detail_limit=5, delay=0)
        with patch.object(Browser, "new_context", new_context):
            products, state = collect(Parameters(keyword="skirt", max_results=2), options, date(2026, 12, 2))
        return products, state, requests

    def test_script_paginates_enriches_and_stops_at_limit(self):
        products, state, requests = self.run_collector()
        selected, _ = select_products(products, Parameters(keyword="skirt", max_results=2), date(2026, 12, 2))
        self.assertEqual(len(selected), 2)
        self.assertEqual(state["status"], "limit_reached")
        self.assertEqual((state["pages"], state["details"]), (2, 2))
        self.assertEqual(len(requests), 4)
        self.assertIn("JSON-LD", selected[0]["evidence"]["listed_at"])

    def test_access_denial_returns_explicit_blocked_state(self):
        products, state, _ = self.run_collector(blocked=True)
        self.assertEqual(products, [])
        self.assertEqual(state["status"], "blocked")
        self.assertIn("403", state["message"])


if __name__ == "__main__":
    unittest.main()

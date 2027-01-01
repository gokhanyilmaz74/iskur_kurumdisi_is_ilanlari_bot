from __future__ import annotations

from html.parser import HTMLParser
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tests._compat import has_module, install_stubs, restore_stubs

_STUB_SNAPSHOT = None


def setUpModule() -> None:
    global _STUB_SNAPSHOT
    _STUB_SNAPSHOT = install_stubs("httpx", "tenacity", "bs4")


def tearDownModule() -> None:
    if _STUB_SNAPSHOT is not None:
        restore_stubs(_STUB_SNAPSHOT)


class _MiniTag:
    """Minimal HTML node for stdlib-backed BeautifulSoup replacement in tests."""

    def __init__(self, tag: str, attrs: dict[str, str]) -> None:
        self.name = tag
        self.attrs = attrs
        self.children: list[_MiniTag] = []
        self.text_parts: list[str] = []
        self.parent: _MiniTag | None = None
        self.decomposed = False

    def get(self, key: str, default: object = None) -> object:
        return self.attrs.get(key, default)

    def decompose(self) -> None:
        self.decomposed = True
        self.children.clear()
        self.text_parts.clear()

    def get_text(self, sep: str = "", strip: bool = False) -> str:
        if self.decomposed:
            return ""
        parts: list[str] = []
        for item in self.text_parts:
            if item:
                parts.append(item)
        for child in self.children:
            if not child.decomposed:
                txt = child.get_text(sep=sep, strip=strip)
                if txt:
                    parts.append(txt)
        joined = sep.join(parts)
        return joined.strip() if strip else joined

    def _iter_descendants(self) -> list[_MiniTag]:
        out: list[_MiniTag] = []
        for c in self.children:
            if not c.decomposed:
                out.append(c)
                out.extend(c._iter_descendants())
        return out

    def find_all(self, name: str | None = None, attrs: dict | None = None) -> list[_MiniTag]:
        res: list[_MiniTag] = []
        for node in self._iter_descendants():
            if name and node.name != name:
                continue
            if attrs:
                ok = True
                for k, v in attrs.items():
                    if v is True:
                        if k not in node.attrs:
                            ok = False
                            break
                    elif node.attrs.get(k) != v:
                        ok = False
                        break
                if not ok:
                    continue
            res.append(node)
        return res

    def find(self, name: str | None = None, id: str | None = None) -> _MiniTag | None:
        for node in self._iter_descendants():
            if name and node.name != name:
                continue
            if id and node.attrs.get("id") != id:
                continue
            return node
        return None

    def _matches_simple(self, selector: str) -> bool:
        if selector == "tr.clickable-row":
            return self.name == "tr" and "clickable-row" in (self.attrs.get("class") or "").split()
        if selector == "a.file-link-tag[href]":
            return (
                self.name == "a"
                and "file-link-tag" in (self.attrs.get("class") or "").split()
                and "href" in self.attrs
            )
        if selector == ".sonGunStyle":
            return "sonGunStyle" in (self.attrs.get("class") or "").split()
        return False

    def select(self, selector: str) -> list[_MiniTag]:
        return [n for n in self._iter_descendants() if n._matches_simple(selector)]

    def select_one(self, selector: str) -> _MiniTag | None:
        hits = self.select(selector)
        return hits[0] if hits else None


class _MiniSoupParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.root = _MiniTag("document", {})
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_dict = {k: (v if v is not None else "") for k, v in attrs}
        node = _MiniTag(tag, attr_dict)
        parent = self.stack[-1]
        node.parent = parent
        parent.children.append(node)
        if tag not in ("br", "img", "input", "hr", "meta", "link"):
            self.stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        for idx in range(len(self.stack) - 1, 0, -1):
            if self.stack[idx].name == tag:
                del self.stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self.stack:
            self.stack[-1].text_parts.append(data)


def _mini_bs4(markup: str, _features: str = "html.parser") -> _MiniTag:
    parser = _MiniSoupParser()
    parser.feed(markup)
    return parser.root


class ScraperUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        import httpx
        import src.domain as domain
        import src.scraper as scraper_mod

        self.httpx = httpx
        self.domain = domain
        self.scraper_mod = scraper_mod

    def test_slugify_tr_reexport_and_unused_build_headers_removed(self) -> None:
        self.assertIs(self.scraper_mod.slugify_tr, self.domain.slugify_tr)
        self.assertFalse(hasattr(self.scraper_mod, "build_headers"))

    def test_dynamic_runtime_getters_honor_env_and_module_override(self) -> None:
        with patch.dict(
            os.environ,
            {"DOWNLOAD_DIR": "/tmp/custom_dl", "MAX_PDF_BYTES": "123456"},
            clear=False,
        ):
            self.assertEqual(self.scraper_mod.get_download_dir(), Path("/tmp/custom_dl"))
            self.assertEqual(self.scraper_mod.get_max_pdf_bytes(), 123456)

            with patch.object(self.scraper_mod, "DOWNLOAD_DIR", Path("/tmp/patched_dl")):
                self.assertEqual(self.scraper_mod.get_download_dir(), Path("/tmp/patched_dl"))

            with patch.object(self.scraper_mod, "MAX_PDF_BYTES", 9999):
                self.assertEqual(self.scraper_mod.get_max_pdf_bytes(), 9999)

    def test_client_disables_automatic_redirects(self) -> None:
        scraper = self.scraper_mod.IskurScraper()
        try:
            self.assertFalse(scraper.client.kwargs.get("follow_redirects"))
        finally:
            scraper.close()

    def test_validate_iskur_url_ssrf_protection(self) -> None:
        self.scraper_mod._validate_iskur_url("https://www.iskur.gov.tr/medya/test.pdf")
        self.scraper_mod._validate_iskur_url("https://media.iskur.gov.tr/file.pdf")

        for bad_url in (
            "http://www.iskur.gov.tr/medya/test.pdf",
            "https://evil.com/test.pdf",
            "https://iskur.gov.tr.evil.com/test.pdf",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ValueError):
                self.scraper_mod._validate_iskur_url(bad_url)

    def test_request_with_safe_redirects_allows_iskur_and_blocks_external(self) -> None:
        scraper = self.scraper_mod.IskurScraper()
        try:
            r1 = self.httpx.Response(302, headers={"Location": "/medya/hedef.pdf"})
            r2 = self.httpx.Response(200, content=b"%PDF-1.4")
            scraper.client.get = MagicMock(side_effect=[r1, r2])

            resp = scraper._request_with_safe_redirects(
                "GET",
                "https://www.iskur.gov.tr/medya/baslangic.pdf",
                headers={},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(
                scraper.client.get.call_args_list[1].args[0],
                "https://www.iskur.gov.tr/medya/hedef.pdf",
            )

            # External redirect must raise BEFORE requesting evil.com
            evil_redirect = self.httpx.Response(302, headers={"Location": "https://evil.com/payload.pdf"})
            scraper.client.get = MagicMock(return_value=evil_redirect)
            with self.assertRaises(ValueError):
                scraper._request_with_safe_redirects(
                    "GET",
                    "https://www.iskur.gov.tr/medya/x.pdf",
                    headers={},
                )
            self.assertEqual(scraper.client.get.call_count, 1)

            # Too many redirects (> 5)
            loop_redirect = self.httpx.Response(302, headers={"Location": "https://www.iskur.gov.tr/loop"})
            scraper.client.get = MagicMock(return_value=loop_redirect)
            with self.assertRaises(ValueError):
                scraper._request_with_safe_redirects(
                    "GET",
                    "https://www.iskur.gov.tr/loop",
                    headers={},
                )
            self.assertEqual(scraper.client.get.call_count, 6)

            # Stream mode also blocks external redirect before following
            scraper.client.stream = MagicMock(return_value=evil_redirect)
            with self.assertRaises(ValueError):
                with scraper._request_with_safe_redirects(
                    "GET",
                    "https://www.iskur.gov.tr/medya/x.pdf",
                    headers={},
                    stream=True,
                ):
                    pass
            self.assertEqual(scraper.client.stream.call_count, 1)
        finally:
            scraper.close()

    def test_fetch_retries_transient_statuses_and_skips_404_403_and_waf(self) -> None:
        scraper = self.scraper_mod.IskurScraper()
        try:
            if has_module("tenacity"):
                # 503 -> 429 -> 200 succeeds with real tenacity retry
                scraper.client.get = MagicMock(
                    side_effect=[
                        self.httpx.Response(503, text="busy"),
                        self.httpx.Response(429, text="rate"),
                        self.httpx.Response(200, text="<html>ok</html>", headers={"content-type": "text/html"}),
                    ]
                )
                with patch("time.sleep"):
                    resp = scraper._fetch("https://www.iskur.gov.tr/ilanlar/")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(scraper.client.get.call_count, 3)
            else:
                # With stubbed tenacity (@retry is a pass-through), verify transient status raises
                # _TransientHttpError (the only HTTP exception class in retry_if_exception_type)
                for status in (429, 500, 502, 503, 504):
                    scraper.client.get = MagicMock(return_value=self.httpx.Response(status, text="busy"))
                    with self.assertRaises(self.scraper_mod._TransientHttpError):
                        scraper._fetch("https://www.iskur.gov.tr/ilanlar/")

            # 404 is NOT retried and does NOT raise _TransientHttpError
            scraper.client.get = MagicMock(return_value=self.httpx.Response(404, text="not found"))
            with self.assertRaises(self.httpx.HTTPStatusError):
                scraper._fetch("https://www.iskur.gov.tr/missing")
            self.assertEqual(scraper.client.get.call_count, 1)

            # 403 is NOT retried and does NOT raise _TransientHttpError
            scraper.client.get = MagicMock(return_value=self.httpx.Response(403, text="forbidden"))
            with self.assertRaises(self.httpx.HTTPStatusError):
                scraper._fetch("https://www.iskur.gov.tr/forbidden")
            self.assertEqual(scraper.client.get.call_count, 1)

            # WAF HTTP 200 raises WafBlockedError without retrying
            scraper.client.get = MagicMock(
                return_value=self.httpx.Response(
                    200,
                    text="<html><body>Request Rejected by policy</body></html>",
                    headers={"content-type": "text/html"},
                )
            )
            with self.assertRaises(self.scraper_mod.WafBlockedError):
                scraper._fetch("https://www.iskur.gov.tr/waf")
            self.assertEqual(scraper.client.get.call_count, 1)
        finally:
            scraper.close()

    def test_fetch_province_links_dropdown_svg_and_target_cities(self) -> None:
        html_dropdown = """
        <html><body>
          <select id="city-dropdown">
            <option value="Adana" data-id="1">Adana (3)</option>
            <option value="Ankara" data-id="6">Ankara (0)</option>
            <option value="İstanbul" data-id="34">İstanbul (5)</option>
          </select>
        </body></html>
        """
        html_svg = """
        <html><body>
          <div id="svg-turkiye-haritasi">
            <g id="35" data-iladi="İzmir" data-count="2"></g>
            <g id="16" data-iladi="Bursa" data-count="0"></g>
          </div>
        </body></html>
        """
        scraper = self.scraper_mod.IskurScraper()
        try:
            with patch.object(self.scraper_mod, "BeautifulSoup", _mini_bs4):
                scraper._fetch = MagicMock(return_value=self.httpx.Response(200, text=html_dropdown))
                with patch.dict(os.environ, {"TARGET_CITIES": ""}, clear=False):
                    links = scraper.fetch_province_links()
                self.assertEqual([name for name, _ in links], ["Adana", "İstanbul"])

                # TARGET_CITIES with invalid '???' must not match anything unintended
                with patch.dict(os.environ, {"TARGET_CITIES": "istanbul,???"}, clear=False):
                    filtered = scraper.fetch_province_links()
                self.assertEqual([name for name, _ in filtered], ["İstanbul"])

                # SVG fallback
                scraper._fetch = MagicMock(return_value=self.httpx.Response(200, text=html_svg))
                with patch.dict(os.environ, {"TARGET_CITIES": ""}, clear=False):
                    svg_links = scraper.fetch_province_links()
                self.assertEqual([name for name, _ in svg_links], ["İzmir"])
        finally:
            scraper.close()

    def test_parse_province_page_validates_urls_and_namespaces_memur(self) -> None:
        html = """
        <html><body><table>
          <tr class="clickable-row" data-file-url="/medya/valid1.pdf">
            <td>25.12.2026 <span class="sonGunStyle">(bugün sona eriyor)</span></td>
            <td>Adana Büyükşehir Belediyesi</td>
            <td><a class="file-link-tag" href="/medya/valid1.pdf">PDF</a></td>
          </tr>
          <tr class="clickable-row" data-file-url="https://evil.com/bad.pdf">
            <td>26.12.2026</td>
            <td>Kötü Niyetli Site</td>
            <td><a class="file-link-tag" href="https://evil.com/bad.pdf">PDF</a></td>
          </tr>
        </table></body></html>
        """
        scraper = self.scraper_mod.IskurScraper()
        try:
            with patch.object(self.scraper_mod, "BeautifulSoup", _mini_bs4):
                scraper._fetch = MagicMock(return_value=self.httpx.Response(200, text=html))
                isci_items = scraper.parse_province_page("Adana", self.scraper_mod.LISTING_URL)
                memur_items = scraper.parse_memur_province_page("Adana", self.scraper_mod.MEMUR_LISTING_URL)

            self.assertEqual(len(isci_items), 1)
            self.assertEqual(isci_items[0]["son_basvuru_tarihi"], "25.12.2026")
            self.assertEqual(isci_items[0]["kurum_adi"], "Adana Büyükşehir Belediyesi")
            self.assertEqual(isci_items[0]["pdf_url"], "https://www.iskur.gov.tr/medya/valid1.pdf")

            self.assertEqual(len(memur_items), 1)
            self.assertEqual(memur_items[0]["ilan_turu"], "memur")
            self.assertNotEqual(isci_items[0]["pdf_url_hash"], memur_items[0]["pdf_url_hash"])
        finally:
            scraper.close()

    def test_download_pdf_saves_isci_and_memur_with_correct_referer(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = self.scraper_mod.IskurScraper()
            try:
                scraper.client.stream = MagicMock(
                    side_effect=[
                        self.httpx.Response(
                            200,
                            content=b"%PDF-1.4\nhello",
                            headers={"content-type": "application/pdf"},
                        ),
                        self.httpx.Response(
                            200,
                            content=b"%PDF-1.4\nmemur",
                            headers={"content-type": "application/pdf"},
                        ),
                    ]
                )
                with patch.object(self.scraper_mod, "DOWNLOAD_DIR", Path(tmpdir)):
                    isci_path = scraper.download_pdf(
                        {
                            "ilan_turu": "isci",
                            "il": "Şanlıurfa",
                            "kurum_adi": "Büyükşehir Belediyesi",
                            "pdf_url": "https://www.iskur.gov.tr/medya/a.pdf",
                            "pdf_url_hash": "abcd1234efgh5678",
                        }
                    )
                    memur_path = scraper.download_pdf(
                        {
                            "ilan_turu": "memur",
                            "il": "Ankara",
                            "kurum_adi": "Çankaya Belediyesi",
                            "pdf_url": "https://www.iskur.gov.tr/medya/b.pdf",
                            "pdf_url_hash": "1234abcd5678efgh",
                        }
                    )

                resolved_tmp = Path(tmpdir).resolve()
                self.assertTrue(Path(isci_path).exists())
                self.assertIn("sanliurfa", isci_path)
                self.assertNotIn("memur", Path(isci_path).relative_to(resolved_tmp).parts)

                self.assertTrue(Path(memur_path).exists())
                self.assertIn("memur", Path(memur_path).relative_to(resolved_tmp).parts)
                self.assertFalse(Path(memur_path).with_suffix(".pdf.part").exists())

                call0_headers = scraper.client.stream.call_args_list[0].kwargs["headers"]
                call1_headers = scraper.client.stream.call_args_list[1].kwargs["headers"]
                self.assertEqual(call0_headers["Referer"], self.scraper_mod.LISTING_URL)
                self.assertEqual(call1_headers["Referer"], self.scraper_mod.MEMUR_LISTING_URL)
            finally:
                scraper.close()

    def test_download_pdf_waf_invalid_and_oversized_not_retried_while_transient_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            scraper = self.scraper_mod.IskurScraper()
            try:
                base_ilan = {
                    "ilan_turu": "isci",
                    "il": "Adana",
                    "kurum_adi": "Kurum",
                    "pdf_url": "https://www.iskur.gov.tr/medya/doc.pdf",
                    "pdf_url_hash": "deadbeef12345678",
                }
                with patch.object(self.scraper_mod, "DOWNLOAD_DIR", Path(tmpdir)):
                    # 1. WAF HTML raises WafBlockedError without retry
                    scraper.client.stream = MagicMock(
                        return_value=self.httpx.Response(
                            200,
                            content=b"<html>The service is unavailable.</html>",
                            headers={"content-type": "text/html"},
                        )
                    )
                    with self.assertRaises(self.scraper_mod.WafBlockedError):
                        scraper.download_pdf(base_ilan)
                    self.assertEqual(scraper.client.stream.call_count, 1)

                    # 2. Non-PDF raises ValueError without retry
                    scraper.client.stream = MagicMock(
                        return_value=self.httpx.Response(
                            200,
                            content=b"NOT_A_PDF",
                            headers={"content-type": "application/octet-stream"},
                        )
                    )
                    with self.assertRaises(ValueError):
                        scraper.download_pdf(base_ilan)
                    self.assertEqual(scraper.client.stream.call_count, 1)

                    # 3. Oversized raises ValueError without retry
                    scraper.client.stream = MagicMock(
                        return_value=self.httpx.Response(
                            200,
                            content=b"%PDF-1.4" + (b"x" * 200),
                            headers={"content-type": "application/pdf"},
                        )
                    )
                    with patch.object(self.scraper_mod, "MAX_PDF_BYTES", 50):
                        with self.assertRaises(ValueError):
                            scraper.download_pdf(base_ilan)
                    self.assertEqual(scraper.client.stream.call_count, 1)

                    # 4. Transient 503 retries (when tenacity active) or raises _TransientHttpError (stubbed)
                    if has_module("tenacity"):
                        scraper.client.stream = MagicMock(
                            side_effect=[
                                self.httpx.Response(503, content=b""),
                                self.httpx.Response(
                                    200,
                                    content=b"%PDF-1.4\nvalid",
                                    headers={"content-type": "application/pdf"},
                                ),
                            ]
                        )
                        with patch("time.sleep"):
                            saved = scraper.download_pdf(base_ilan)
                        self.assertEqual(scraper.client.stream.call_count, 2)
                        self.assertTrue(Path(saved).exists())
                    else:
                        scraper.client.stream = MagicMock(return_value=self.httpx.Response(503, content=b""))
                        with self.assertRaises(self.scraper_mod._TransientHttpError):
                            scraper.download_pdf(base_ilan)
                        self.assertEqual(scraper.client.stream.call_count, 1)

                    # 5. Path traversal guard raises ValueError
                    with patch.object(self.scraper_mod, "slugify_tr", return_value="../../outside"):
                        with self.assertRaises(ValueError):
                            scraper.download_pdf(base_ilan)
            finally:
                scraper.close()

    def test_stream_pdf_handles_sub4_byte_chunks_chunked_waf_zero_byte_and_bounds(self) -> None:
        class _ChunkedResponse:
            def __init__(self, chunks, headers=None, status_code=200):
                self._chunks = chunks
                self.headers = headers or {}
                self.status_code = status_code

            def raise_for_status(self):
                return None

            def iter_bytes(self, chunk_size=65536):
                return iter(self._chunks)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        scraper = self.scraper_mod.IskurScraper()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir) / "doc.pdf.part"

                # 1. Sub-4-byte initial chunks: b"%", b"PD", b"F-1.4..."
                scraper.client.stream = MagicMock(
                    return_value=_ChunkedResponse(
                        [b"  ", b"%", b"PD", b"F-1.4\nbody"],
                        headers={"content-type": "application/pdf"},
                    )
                )
                nbytes = scraper._stream_pdf_to_disk(
                    "https://www.iskur.gov.tr/medya/sub4.pdf",
                    headers={},
                    tmp_path=tmp_path,
                    max_pdf_bytes=1024,
                )
                self.assertEqual(nbytes, len(b"  %PDF-1.4\nbody"))
                self.assertEqual(tmp_path.read_bytes(), b"  %PDF-1.4\nbody")
                tmp_path.unlink(missing_ok=True)

                # 2. Chunked WAF HTML detection across small chunks
                scraper.client.stream = MagicMock(
                    return_value=_ChunkedResponse(
                        [b"<ht", b"ml><bo", b"dy>Request ", b"Rejected</body></html>"],
                        headers={"content-type": "text/html"},
                    )
                )
                with self.assertRaises(self.scraper_mod.WafBlockedError):
                    scraper._stream_pdf_to_disk(
                        "https://www.iskur.gov.tr/medya/waf.pdf",
                        headers={},
                        tmp_path=tmp_path,
                        max_pdf_bytes=1024,
                    )
                self.assertFalse(tmp_path.exists())

                # 3. 0-byte PDF rejection
                scraper.client.stream = MagicMock(
                    return_value=_ChunkedResponse([], headers={"content-type": "application/pdf"})
                )
                with self.assertRaises(ValueError):
                    scraper._stream_pdf_to_disk(
                        "https://www.iskur.gov.tr/medya/empty.pdf",
                        headers={},
                        tmp_path=tmp_path,
                        max_pdf_bytes=1024,
                    )

                # 4. Non-positive max_pdf_bytes rejected in _stream_pdf_to_disk and fallback in get_max_pdf_bytes
                with self.assertRaises(ValueError):
                    scraper._stream_pdf_to_disk(
                        "https://www.iskur.gov.tr/medya/x.pdf",
                        headers={},
                        tmp_path=tmp_path,
                        max_pdf_bytes=0,
                    )

            with patch.dict(os.environ, {"MAX_PDF_BYTES": "0"}, clear=False):
                self.assertEqual(self.scraper_mod.get_max_pdf_bytes(), 25 * 1024 * 1024)
            with patch.dict(os.environ, {"MAX_PDF_BYTES": "-10"}, clear=False):
                self.assertEqual(self.scraper_mod.get_max_pdf_bytes(), 25 * 1024 * 1024)
            with patch.object(self.scraper_mod, "MAX_PDF_BYTES", 0):
                self.assertEqual(self.scraper_mod.get_max_pdf_bytes(), 25 * 1024 * 1024)

            # 5. _fetch enforces MAX_HTML_BYTES cap
            scraper.client.get = MagicMock(
                return_value=self.httpx.Response(
                    200,
                    content=b"x" * 100,
                    headers={"content-type": "text/html"},
                )
            )
            with patch.object(self.scraper_mod, "MAX_HTML_BYTES", 50):
                with self.assertRaises(ValueError):
                    scraper._fetch("https://www.iskur.gov.tr/huge.html")
        finally:
            scraper.close()


if __name__ == "__main__":
    unittest.main()

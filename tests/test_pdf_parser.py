from __future__ import annotations

import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

from tests._compat import install_stubs, restore_stubs

_STUB_SNAPSHOT = None


def setUpModule() -> None:
    global _STUB_SNAPSHOT
    _STUB_SNAPSHOT = install_stubs("httpx", "fitz", "pytesseract", "PIL")


def tearDownModule() -> None:
    if _STUB_SNAPSHOT is not None:
        restore_stubs(_STUB_SNAPSHOT)


def _make_fake_page(native_text: str = "") -> MagicMock:
    page = MagicMock()
    page.get_text.return_value = native_text
    pix = MagicMock()
    pix.width = 10
    pix.height = 10
    pix.samples = b"\x00" * 100
    pix.tobytes.return_value = b"fake-jpeg"
    page.get_pixmap.return_value = pix
    return page


class _FakeDoc:
    def __init__(self, pages: list[MagicMock]) -> None:
        self._pages = pages

    def __getitem__(self, item):
        return self._pages[item]

    def __enter__(self) -> "_FakeDoc":
        return self

    def __exit__(self, *args) -> None:
        return None


class PdfParserUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        import fitz
        import httpx
        import pytesseract
        from PIL import Image, ImageOps
        import src.pdf_parser as parser

        self.fitz = fitz
        self.httpx = httpx
        self.pytesseract = pytesseract
        self.Image = Image
        self.ImageOps = ImageOps
        self.parser = parser

    def test_dynamic_gemini_model_and_dead_helpers_removed(self) -> None:
        self.assertFalse(hasattr(self.parser, "_extract_text_native"))
        self.assertFalse(hasattr(self.parser, "_extract_text_ocr"))

        with patch.dict(os.environ, {"GEMINI_MODEL": "gemini-3.5-flash-lite"}, clear=False):
            self.assertEqual(self.parser.get_gemini_model(), "gemini-3.5-flash-lite")

        with patch.dict(os.environ, {"GEMINI_MODEL": "gemini-2.5-pro"}, clear=False):
            self.assertEqual(self.parser.get_gemini_model(), "gemini-2.5-pro")

        with patch.object(self.parser, "GEMINI_MODEL", "custom-test-model"):
            self.assertEqual(self.parser.get_gemini_model(), "custom-test-model")

    def test_parse_fields_from_text_regex_fixes(self) -> None:
        sample = (
            "Meslek Adı: Şoför\n"
            "Açık İş Sayısı: L\n"
            "Başvuru Tarihleri: 10.05.2026 - 15.05.2026\n"
        )
        parsed = self.parser.parse_fields_from_text(sample)
        self.assertEqual(parsed["meslek_adi"], "Şoför")
        self.assertEqual(parsed["acik_is_sayisi"], "1")
        self.assertEqual(parsed["basvuru_tarihleri"], "10.05.2026 - 15.05.2026")

        # 'z' must not be parsed as acik_is_sayisi or swallowed by prefix
        bogus = "Meslek Adı: Bekçi\nAçık İş Sayısı: z\nBaşvuru Tarihleri: nde 18 yaşını bitirmiş"
        parsed_bogus = self.parser.parse_fields_from_text(bogus)
        self.assertEqual(parsed_bogus["meslek_adi"], "Bekçi")
        self.assertIsNone(parsed_bogus["acik_is_sayisi"])
        self.assertIsNone(parsed_bogus["basvuru_tarihleri"])

    def test_looks_like_garbage_allows_bullet_lists_and_rejects_ocr_noise(self) -> None:
        self.assertTrue(self.parser._looks_like_garbage("r MO MERİ Kİ EA"))
        self.assertTrue(self.parser._looks_like_garbage("LAçki$Says:ı,,*(«"))
        self.assertFalse(self.parser._looks_like_garbage("• Şoför — 1\n• Aşçı — 2"))
        self.assertFalse(self.parser._looks_like_garbage("• Zabıta Memuru — 27 kişi (P93 / 70)"))

    def test_call_gemini_vision_handles_empty_candidates_fences_and_retries(self) -> None:
        page = _make_fake_page()
        mock_client = MagicMock()

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False):
            # Empty candidates -> {} without IndexError
            mock_client.post.return_value = self.httpx.Response(200, json_data={"candidates": []})
            self.assertEqual(self.parser._extract_with_gemini_vision(page, client=mock_client), {})

            # 503 then 200 with markdown fences + long acik_is_sayisi
            fenced_json = '```json\n{"meslek_adi": "Temizlik İşçisi", "acik_is_sayisi": "' + ("9" * 80) + '", "basvuru_tarihleri": "11.06.2026"}\n```'
            mock_client.post.side_effect = [
                self.httpx.Response(503, text="unavailable"),
                self.httpx.Response(
                    200,
                    json_data={"candidates": [{"content": {"parts": [{"text": fenced_json}]}}]},
                ),
            ]
            with patch("time.sleep"):
                res = self.parser._extract_with_gemini_vision(page, client=mock_client)

            self.assertEqual(res["meslek_adi"], "Temizlik İşçisi")
            self.assertEqual(len(res["acik_is_sayisi"]), 50)
            self.assertEqual(res["basvuru_tarihleri"], "11.06.2026")
            sent_headers = mock_client.post.call_args_list[0].kwargs["headers"]
            self.assertEqual(sent_headers["x-goog-api-key"], "test-key")

            # Memur Vision schema omits kurum_adi and keeps multiline meslek_adi
            memur_json = (
                '{"kurum_adi": "Yoksay", "meslek_adi": "• Zabıta — 5 kişi\\n• İtfaiye — 3 kişi", '
                '"acik_is_sayisi": "8", "basvuru_tarihleri": "01.07.2026 - 05.07.2026", '
                '"kpss_bilgisi": "P93 / 70", "egitim_sartlari": "Önlisans", "ozel_sartlar": "B sınıfı ehliyet"}'
            )
            mock_client.post.side_effect = None
            mock_client.post.return_value = self.httpx.Response(
                200,
                json_data={"candidates": [{"content": {"parts": [{"text": memur_json}]}}]},
            )
            memur_res = self.parser._extract_memur_with_gemini_vision(page, client=mock_client)
            self.assertNotIn("kurum_adi", memur_res)
            self.assertIn("\n", memur_res["meslek_adi"])
            self.assertEqual(memur_res["acik_is_sayisi"], "8")

    def test_extract_ilan_details_clears_garbage_triggers_ocr_and_joins_line_boundaries(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tf.write(b"%PDF-1.4 dummy")
            pdf_path = tf.name

        try:
            # Page 1: Stage 2 has garbage meslek_adi & missing acik_is_sayisi -> Stage 3 OCR repairs both
            # Page 2: Valid native text -> combined at line boundary <= 500
            p1 = _make_fake_page(
                "Meslek Adı: r MO MERİ Kİ EA\nBaşvuru Tarihleri: 12.06.2026 - 18.06.2026\n"
            )
            p2 = _make_fake_page(
                "Meslek Adı: " + ("A" * 440) + "\nAçık İş Sayısı: 3\nBaşvuru Tarihleri: 12.06.2026\n"
            )

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False),
                patch.object(self.fitz, "open", return_value=_FakeDoc([p1, p2])),
                patch.object(self.Image, "frombytes", return_value=MagicMock()),
                patch.object(self.ImageOps, "autocontrast", side_effect=lambda img: img),
                patch.object(
                    self.pytesseract,
                    "image_to_string",
                    return_value="Meslek Adı: Temizlik Görevlisi\nAçık İş Sayısı: 2",
                ),
            ):
                details = self.parser.extract_ilan_details(pdf_path)

            self.assertEqual(details["acik_is_sayisi"], "5")
            self.assertEqual(details["basvuru_tarihleri"], "12.06.2026 - 18.06.2026")
            self.assertIn("• Temizlik Görevlisi — 2 kişi (12.06.2026 - 18.06.2026)", details["meslek_adi"])
            # Line 2 would exceed 500 chars so _join_lines_within_limit stops cleanly at line boundary
            self.assertLessEqual(len(details["meslek_adi"]), 500)
            self.assertNotIn("A" * 10, details["meslek_adi"])
        finally:
            Path(pdf_path).unlink(missing_ok=True)

    def test_extract_ilan_details_reuses_http_client_across_pages(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tf.write(b"%PDF-1.4 dummy")
            pdf_path = tf.name

        try:
            p1 = _make_fake_page("")
            p2 = _make_fake_page("")
            client_instance = MagicMock()
            client_instance.__enter__.return_value = client_instance
            client_instance.__exit__.return_value = None
            client_instance.post.return_value = self.httpx.Response(
                200,
                json_data={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": '{"meslek_adi": "Büro İşçisi", "acik_is_sayisi": "1", "basvuru_tarihleri": "01.08.2026"}'
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": "k"}, clear=False),
                patch.object(self.httpx, "Client", return_value=client_instance) as client_cls,
                patch.object(self.fitz, "open", return_value=_FakeDoc([p1, p2])),
            ):
                details = self.parser.extract_ilan_details(pdf_path)

            self.assertEqual(client_cls.call_count, 1)
            self.assertEqual(client_instance.post.call_count, 2)
            self.assertEqual(details["acik_is_sayisi"], "2")
        finally:
            Path(pdf_path).unlink(missing_ok=True)

    def test_parse_memur_fields_from_text_parses_count_and_ozel_sartlar(self) -> None:
        text = (
            "Kadro Unvanı: Zabıta Memuru\n"
            "Toplam Kadro Sayısı: 15\n"
            "Başvuru Tarihleri: 11.01.2027 - 15.01.2027\n"
            "KPSS P93 puan türünden en az 70 puan almış olmak\n"
            "Herhangi bir önlisans programından mezun olmak\n"
            "Özel Şartlar: En az B sınıfı sürücü belgesine sahip olmak ve 30 yaşını doldurmamış olmak\n"
        )
        parsed = self.parser.parse_memur_fields_from_text(text)
        self.assertEqual(parsed["meslek_adi"], "Zabıta Memuru")
        self.assertEqual(parsed["acik_is_sayisi"], "15")
        self.assertEqual(parsed["basvuru_tarihleri"], "11.01.2027 - 15.01.2027")
        self.assertEqual(parsed["kpss_bilgisi"], "P93 / En az 70 puan")
        self.assertIn("önlisans", parsed["egitim_sartlari"].lower())
        self.assertIn("sürücü belgesine", parsed["ozel_sartlar"])

    def test_extract_memur_details_multipage_merge_and_ocr_fallback(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tf.write(b"%PDF-1.4 dummy")
            pdf_path = tf.name

        try:
            # Page 1: Native text misses meslek_adi & basvuru_tarihleri -> triggers OCR fallback
            p1 = _make_fake_page("KPSS P93 en az 70 puan\nToplam Kadro Sayısı: 4\n")
            # Page 2: Native text complete (no OCR needed)
            p2 = _make_fake_page(
                "Kadro Unvanı: • İtfaiye Eri\n"
                "Toplam Kadro Sayısı: 6\n"
                "Başvuru Tarihleri: 02.09.2026 - 06.09.2026\n"
                "KPSS P93 en az 65 puan\n"
            )

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False),
                patch.object(self.fitz, "open", return_value=_FakeDoc([p1, p2])),
                patch.object(self.Image, "frombytes", return_value=MagicMock()),
                patch.object(self.ImageOps, "autocontrast", side_effect=lambda img: img),
                patch.object(
                    self.pytesseract,
                    "image_to_string",
                    side_effect=[
                        # First OCR strategy (200, 6, False) gives garbage meslek -> tries next strategy
                        "Kadro Unvanı: r MO MERİ Kİ EA",
                        # Second OCR strategy (300, 6, False) succeeds
                        "Kadro Unvanı: • Zabıta Memuru\nBaşvuru Tarihleri: 02.09.2026 - 06.09.2026\n",
                    ],
                ) as mock_ocr,
            ):
                details = self.parser.extract_memur_details(pdf_path)

            self.assertEqual(mock_ocr.call_count, 2)
            # Bullet prefixes normalized without '• • '
            self.assertEqual(details["meslek_adi"], "• Zabıta Memuru\n• İtfaiye Eri")
            self.assertEqual(details["acik_is_sayisi"], "10")
            self.assertEqual(details["basvuru_tarihleri"], "02.09.2026 - 06.09.2026")
            self.assertEqual(
                details["kpss_bilgisi"],
                "P93 / En az 70 puan | P93 / En az 65 puan",
            )
        finally:
            Path(pdf_path).unlink(missing_ok=True)

    def test_missing_or_corrupt_pdf_returns_empty_cleanly(self) -> None:
        empty_isci = self.parser.extract_ilan_details(None)
        self.assertEqual(empty_isci, {"meslek_adi": None, "acik_is_sayisi": None, "basvuru_tarihleri": None})

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tf.write(b"%PDF-1.4")
            pdf_path = tf.name
        try:
            with patch.object(self.fitz, "open", side_effect=RuntimeError("corrupt pdf")):
                self.assertEqual(
                    self.parser.extract_memur_details(pdf_path),
                    {
                        "meslek_adi": None,
                        "acik_is_sayisi": None,
                        "basvuru_tarihleri": None,
                        "kpss_bilgisi": None,
                        "egitim_sartlari": None,
                        "ozel_sartlar": None,
                    },
                )
        finally:
            Path(pdf_path).unlink(missing_ok=True)

    def test_render_page_pixmap_bounds_dpi_rejects_1dpi_bomb_and_post_render_oversize(self) -> None:
        # 1. Normal A4 page (595 x 842 pts) at 300 DPI retains exact DPI=300
        a4_page = _make_fake_page()
        a4_page.rect = types.SimpleNamespace(width=595.0, height=842.0)
        a4_page.get_pixmap.return_value = types.SimpleNamespace(width=2480, height=3508)
        self.parser._render_page_pixmap(a4_page, 300, colorspace=self.fitz.csGRAY)
        self.assertEqual(a4_page.get_pixmap.call_args.kwargs["dpi"], 300)
        self.assertEqual(a4_page.get_pixmap.call_args.kwargs["colorspace"], self.fitz.csGRAY)

        # 2. Oversized MediaBox (1500 x 1500 pts -> 6250 px at 300 DPI) scales down with 1px margin (4095 target)
        wide_page = _make_fake_page()
        wide_page.rect = types.SimpleNamespace(width=1500.0, height=1500.0)
        wide_page.get_pixmap.return_value = types.SimpleNamespace(width=4083, height=4083)
        self.parser._render_page_pixmap(wide_page, 300)
        called_dpi = wide_page.get_pixmap.call_args.kwargs["dpi"]
        self.assertEqual(called_dpi, int(300 * (4095 / (1500.0 * 300 / 72.0))))
        self.assertLessEqual(1500.0 * called_dpi / 72.0, 4096)

        # 3. Total pixel cap scaling (square page within max_dim_px=4096 but > max_total_pixels)
        area_page = _make_fake_page()
        area_page.rect = types.SimpleNamespace(width=720.0, height=720.0)  # 3000x3000 at 300 DPI
        area_page.get_pixmap.return_value = types.SimpleNamespace(width=990, height=990)
        self.parser._render_page_pixmap(area_page, 300, max_dim_px=4096, max_total_pixels=1_000_000)
        area_dpi = area_page.get_pixmap.call_args.kwargs["dpi"]
        self.assertLess(area_dpi, 300)
        self.assertLessEqual((720.0 * area_dpi / 72.0) ** 2, 1_000_000)

        # 4. Extreme PDF bomb where even 1 DPI exceeds max_dim_px -> ValueError before get_pixmap
        bomb_page = _make_fake_page()
        bomb_page.rect = types.SimpleNamespace(width=72.0 * 5000, height=720.0)
        with self.assertRaises(ValueError):
            self.parser._render_page_pixmap(bomb_page, 300)
        bomb_page.get_pixmap.assert_not_called()

        # 5. Post-render dimension rejection if get_pixmap returns oversized dimensions
        bad_render_page = _make_fake_page()
        bad_render_page.rect = types.SimpleNamespace(width=595.0, height=842.0)
        bad_render_page.get_pixmap.return_value = types.SimpleNamespace(width=5000, height=100)
        with self.assertRaises(ValueError):
            self.parser._render_page_pixmap(bad_render_page, 300)

    def test_ocr_timeout_30_and_oversized_page_resilience_preserves_native_and_prior_pages(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tf.write(b"%PDF-1.4 dummy")
            pdf_path = tf.name

        try:
            # Page 1: normal OCR succeeds and passes timeout=30
            p1 = _make_fake_page("")
            p1.rect = types.SimpleNamespace(width=595.0, height=842.0)
            # Page 2: oversized MediaBox triggers ValueError in Priority 3 OCR, but has native text for basvuru_tarihleri
            p2 = _make_fake_page(
                "Başvuru Tarihleri: 05.10.2026 - 10.10.2026\n"
                "Bu sayfada meslek ve sayı eksik ama tarih native metinde var."
            )
            p2.rect = types.SimpleNamespace(width=72.0 * 5000, height=720.0)

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False),
                patch.object(self.fitz, "open", return_value=_FakeDoc([p1, p2])),
                patch.object(self.Image, "frombytes", return_value=MagicMock()),
                patch.object(self.ImageOps, "autocontrast", side_effect=lambda img: img),
                patch.object(
                    self.pytesseract,
                    "image_to_string",
                    return_value="Meslek Adı: Aşçı\nAçık İş Sayısı: 2\nBaşvuru Tarihleri: 01.10.2026",
                ) as mock_ocr,
            ):
                isci_details = self.parser.extract_ilan_details(pdf_path)

            self.assertEqual(mock_ocr.call_count, 1)
            self.assertEqual(mock_ocr.call_args.kwargs["timeout"], 30)
            self.assertIn("Aşçı", isci_details["meslek_adi"])
            self.assertEqual(isci_details["acik_is_sayisi"], "2")

            # Also verify memur extractor passes timeout=30 and preserves partial native fields on ValueError
            mp1 = _make_fake_page("KPSS P3 en az 75 puan\nToplam Kadro Sayısı: 3\n" + ("x" * 20))
            mp1.rect = types.SimpleNamespace(width=72.0 * 5000, height=720.0)
            mp2 = _make_fake_page("")
            mp2.rect = types.SimpleNamespace(width=595.0, height=842.0)

            with (
                patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False),
                patch.object(self.fitz, "open", return_value=_FakeDoc([mp1, mp2])),
                patch.object(self.Image, "frombytes", return_value=MagicMock()),
                patch.object(self.ImageOps, "autocontrast", side_effect=lambda img: img),
                patch.object(
                    self.pytesseract,
                    "image_to_string",
                    side_effect=[
                        RuntimeError("transient ocr error"),
                        "Kadro Unvanı: • Memur\nBaşvuru Tarihleri: 02.10.2026 - 08.10.2026\nKPSS P3 en az 70 puan\n",
                    ],
                ) as mock_memur_ocr,
            ):
                memur_details = self.parser.extract_memur_details(pdf_path)

            self.assertEqual(mock_memur_ocr.call_count, 2)
            self.assertEqual(mock_memur_ocr.call_args.kwargs["timeout"], 30)
            self.assertEqual(memur_details["acik_is_sayisi"], "3")
            self.assertIn("P3 / En az 75 puan", memur_details["kpss_bilgisi"])
            self.assertIn("Memur", memur_details["meslek_adi"])
        finally:
            Path(pdf_path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()

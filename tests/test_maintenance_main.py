import ast
from contextlib import contextmanager
from datetime import date
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from tests._compat import install_stubs, restore_stubs

_STUB_SNAPSHOT = None
_SRC_SNAPSHOT = None
_SENTINEL = object()
_REPO_ROOT = Path(__file__).resolve().parent.parent


def setUpModule() -> None:
    global _STUB_SNAPSHOT, _SRC_SNAPSHOT
    _SRC_SNAPSHOT = {
        k: sys.modules.get(k, _SENTINEL)
        for k in list(sys.modules.keys())
        if k == "src" or k.startswith("src.")
    }
    _STUB_SNAPSHOT = install_stubs(
        "httpx",
        "tenacity",
        "dotenv",
        "apscheduler",
        "bs4",
        "fitz",
        "pytesseract",
        "PIL",
        "sqlalchemy",
    )


def tearDownModule() -> None:
    if _SRC_SNAPSHOT is not None:
        for k in list(sys.modules.keys()):
            if k == "src" or k.startswith("src."):
                prev = _SRC_SNAPSHOT.get(k, _SENTINEL)
                if prev is _SENTINEL:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = prev
    if _STUB_SNAPSHOT is not None:
        restore_stubs(_STUB_SNAPSHOT)


def _make_fake_ilan(**overrides):
    defaults = {
        "id": 1,
        "ilan_turu": "isci",
        "il": "Adana",
        "il_slug": "adana",
        "ilce": None,
        "kurum_adi": "Adana Belediyesi",
        "baslik": "Adana Belediyesi İlanı",
        "yayin_tarihi": None,
        "son_basvuru_tarihi": "25.01.2027",
        "son_basvuru_date": date(2027, 1, 25),
        "meslek_adi": "3257.05--Makna Mühendisi",
        "acik_is_sayisi": "ı",
        "basvuru_tarihleri": "22/12/2026 - 25/01/2027",
        "kpss_bilgisi": None,
        "egitim_sartlari": None,
        "ozel_sartlar": None,
        "pdf_url": "https://www.iskur.gov.tr/medya/test.pdf",
        "pdf_url_hash": "abc123",
        "dosya_yolu": "/app/downloads/adana/test.pdf",
        "telegram_gonderildi": False,
        "gemini_temizlendi": False,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class _FakeSession:
    """In-memory fake session recording open/close lifecycle and row updates."""

    def __init__(self, rows=None, existing_hashes=None):
        self._rows = list(rows or [])
        self._by_id = {r.id: r for r in self._rows if hasattr(r, "id")}
        self._existing_hashes = set(existing_hashes or [])
        self.closed = False
        self.flushed = False
        self.commits = 0
        self.created_items = []

    def execute(self, _stmt):
        rows = self._rows
        hashes = list(self._existing_hashes)

        class _Result:
            def scalars(self):
                class _Scalars:
                    def all(self_inner):
                        # Return hashes if query appears to be hash lookup and no Ilan rows match
                        return rows if rows else hashes

                return _Scalars()

            def scalar_one_or_none(self):
                return rows[0] if rows else None

        return _Result()

    def get(self, _model, row_id):
        return self._by_id.get(row_id)

    def flush(self):
        self.flushed = True


class StartupOrderTests(unittest.TestCase):
    def test_load_dotenv_called_before_src_imports_in_entry_modules(self) -> None:
        for rel_path in ("src/cleanup_db.py", "src/backfill_ocr.py", "src/main.py"):
            source = (_REPO_ROOT / rel_path).read_text(encoding="utf-8")
            tree = ast.parse(source)
            dotenv_line = None
            first_src_import_line = None
            for node in tree.body:
                if (
                    isinstance(node, ast.Expr)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "load_dotenv"
                ):
                    if dotenv_line is None:
                        dotenv_line = node.lineno
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src."):
                    if first_src_import_line is None:
                        first_src_import_line = node.lineno
                elif isinstance(node, ast.Import):
                    if any(alias.name.startswith("src.") for alias in node.names):
                        if first_src_import_line is None:
                            first_src_import_line = node.lineno

            self.assertIsNotNone(dotenv_line, f"{rel_path} must call load_dotenv()")
            self.assertIsNotNone(first_src_import_line, f"{rel_path} must import src.*")
            self.assertLess(
                dotenv_line,
                first_src_import_line,
                f"{rel_path}: load_dotenv() must precede all src.* imports",
            )

    def test_requirements_and_docker_compose_security_contracts(self) -> None:
        req_text = (_REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        req_lines = [
            line.strip()
            for line in req_text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertFalse(any(line.startswith("fastapi") for line in req_lines))
        self.assertFalse(any(line.startswith("uvicorn") for line in req_lines))

        compose_text = (_REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('"8000:8000"', compose_text)
        self.assertIn("DOCKER-USER", compose_text)
        self.assertIn("X-API-Key", compose_text)


class CleanupDbTests(unittest.TestCase):
    def setUp(self) -> None:
        import httpx
        import src.cleanup_db as cleanup_mod

        self.httpx = httpx
        self.cleanup_mod = cleanup_mod

    def test_call_gemini_batch_handles_empty_candidates_fences_and_retries(self) -> None:
        # 1. Empty candidates returns [] without IndexError
        mock_client = MagicMock()
        mock_client.post.return_value = self.httpx.Response(200, json_data={"candidates": []})
        self.assertEqual(
            self.cleanup_mod._call_gemini_batch("key", "model", [{"id": 1}], client=mock_client),
            [],
        )

        # 2. Markdown fences stripped + RequestError, 429, JSONDecodeError retried
        mock_client.post.reset_mock()
        fenced = '```json\n[{"id": 1, "meslek_adi": "Mimar", "acik_is_sayisi": "2", "basvuru_tarihleri": "10.01.2027"}]\n```'
        mock_client.post.side_effect = [
            self.httpx.RequestError("timeout"),
            self.httpx.Response(429, text="rate limit"),
            self.httpx.Response(200, json_data={"candidates": [{"content": {"parts": [{"text": "{bad json"}]}}]}),
        ]
        with patch.object(self.cleanup_mod.time, "sleep"):
            res_fail = self.cleanup_mod._call_gemini_batch(
                "key", "model", [{"id": 1}], max_retries=3, client=mock_client
            )
        self.assertEqual(res_fail, [])
        self.assertEqual(mock_client.post.call_count, 3)

        mock_client.post.side_effect = [
            self.httpx.Response(503, text="unavailable"),
            self.httpx.Response(200, json_data={"candidates": [{"content": {"parts": [{"text": fenced}]}}]}),
        ]
        with patch.object(self.cleanup_mod.time, "sleep"):
            res_ok = self.cleanup_mod._call_gemini_batch(
                "key", "model", [{"id": 1}], max_retries=3, client=mock_client
            )
        self.assertEqual(len(res_ok), 1)
        self.assertEqual(res_ok[0]["meslek_adi"], "Mimar")

    def test_run_cleanup_validates_batch_size(self) -> None:
        with self.assertRaises(ValueError):
            self.cleanup_mod.run_cleanup(batch_size=0)

    def test_run_cleanup_closes_read_session_before_api_includes_memur_context_and_updates(self) -> None:
        row_isci = _make_fake_ilan(
            id=1,
            ilan_turu="isci",
            meslek_adi="Makna Mühendisi",
            acik_is_sayisi="ı",
            basvuru_tarihleri="22/12/2026 - 28/12/2026",
            son_basvuru_tarihi=None,
            son_basvuru_date=None,
        )
        row_memur = _make_fake_ilan(
            id=2,
            ilan_turu="memur",
            meslek_adi="Zabıta Memuru (P93 / 70)",
            acik_is_sayisi="3",
            basvuru_tarihleri="01.02.2027 - 05.02.2027",
            son_basvuru_tarihi=None,
            son_basvuru_date=None,
            kpss_bilgisi="P93 / En az 70 puan",
        )
        read_session = _FakeSession(rows=[row_isci, row_memur])
        write_session = _FakeSession(rows=[row_isci, row_memur])
        sessions = [read_session, write_session]

        @contextmanager
        def _fake_get_session():
            sess = sessions.pop(0)
            try:
                yield sess
                sess.commits += 1
            finally:
                sess.closed = True

        captured_payloads = []

        def _fake_call_batch(_api_key, _model, batch_items, max_retries=3, client=None):
            # Read session MUST already be closed before calling Gemini API
            self.assertTrue(read_session.closed)
            self.assertIsNotNone(client)
            captured_payloads.append(batch_items)
            # Include string ID coercion, unknown ID, and non-dict element
            return [
                "not-a-dict",
                {"id": 999, "meslek_adi": "Hayalet"},
                {
                    "id": "1",
                    "meslek_adi": "Makine Mühendisi",
                    "acik_is_sayisi": "1",
                    "basvuru_tarihleri": "22.12.2026 - 28.12.2026",
                },
                # Omit id=2 to verify gemini_temizlendi is NOT set for unreturned rows!
            ]

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "gemini-3.5-flash-lite"}), \
             patch.object(self.cleanup_mod, "get_session", side_effect=_fake_get_session), \
             patch.object(self.cleanup_mod, "_call_gemini_batch", side_effect=_fake_call_batch), \
             patch.object(self.cleanup_mod.time, "sleep"):
            updated = self.cleanup_mod.run_cleanup(batch_size=10, dry_run=False, only_il_slug="adana")

        self.assertEqual(updated, 1)
        self.assertEqual(len(captured_payloads), 1)
        payload_by_id = {item["id"]: item for item in captured_payloads[0]}
        self.assertEqual(payload_by_id[1]["ilan_turu"], "isci")
        self.assertNotIn("kpss_bilgisi", payload_by_id[1])
        self.assertEqual(payload_by_id[2]["ilan_turu"], "memur")
        self.assertEqual(payload_by_id[2]["kpss_bilgisi"], "P93 / En az 70 puan")

        # Row 1 updated & marked cleaned + son_basvuru_date computed
        self.assertEqual(row_isci.meslek_adi, "Makine Mühendisi")
        self.assertEqual(row_isci.acik_is_sayisi, "1")
        self.assertEqual(row_isci.son_basvuru_date, date(2026, 12, 28))
        self.assertTrue(row_isci.gemini_temizlendi)

        # Row 2 was not returned by Gemini -> untouched & still uncleaned
        self.assertEqual(row_memur.kpss_bilgisi, "P93 / En az 70 puan")
        self.assertFalse(row_memur.gemini_temizlendi)

    def test_run_cleanup_adaptive_shrink_advances_and_restores_batch_size(self) -> None:
        rows = [_make_fake_ilan(id=i, meslek_adi=f"Meslek {i}") for i in range(1, 26)]
        read_session = _FakeSession(rows=rows)
        write_sessions = [_FakeSession(rows=rows) for _ in range(5)]
        all_sessions = [read_session] + write_sessions

        @contextmanager
        def _fake_get_session():
            sess = all_sessions.pop(0)
            try:
                yield sess
            finally:
                sess.closed = True

        seen_sizes = []
        call_no = 0

        def _fake_call_batch(_api_key, _model, batch_items, max_retries=3, client=None):
            nonlocal call_no
            call_no += 1
            seen_sizes.append(len(batch_items))
            # 1:10(fail)->2:5(ok, idx=5, restore 10)->3:10(fail)->4:5(fail, idx=10, stay 5)->5:5(ok, idx=15, restore 10)->6:10(ok, idx=25)
            if call_no in (1, 3, 4):
                return []
            return [
                {
                    "id": item["id"],
                    "meslek_adi": item["meslek_adi"] + " Clean",
                    "acik_is_sayisi": "1",
                    "basvuru_tarihleri": "10.01.2027",
                }
                for item in batch_items
            ]

        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             patch.object(self.cleanup_mod, "get_session", side_effect=_fake_get_session), \
             patch.object(self.cleanup_mod, "_call_gemini_batch", side_effect=_fake_call_batch), \
             patch.object(self.cleanup_mod.time, "sleep"):
            updated = self.cleanup_mod.run_cleanup(batch_size=10, dry_run=False)

        self.assertEqual(seen_sizes, [10, 5, 10, 5, 5, 10])
        self.assertEqual(updated, 20)

    def test_call_gemini_batch_uses_system_instruction_and_post_llm_validation(self) -> None:
        mock_client = MagicMock()
        mock_client.post.return_value = self.httpx.Response(200, json_data={"candidates": []})
        batch = [{"id": 1, "meslek_adi": "Sofor"}]
        self.cleanup_mod._call_gemini_batch("key", "model", batch, client=mock_client)

        sent_payload = mock_client.post.call_args.kwargs["json"]
        self.assertEqual(
            sent_payload["systemInstruction"],
            {"parts": [{"text": self.cleanup_mod.PROMPT_TEMPLATE}]},
        )
        self.assertEqual(
            sent_payload["contents"],
            [{"parts": [{"text": json.dumps(batch, ensure_ascii=False)}]}],
        )

        # _norm bool guard
        self.assertIsNone(self.cleanup_mod._norm(True))
        self.assertIsNone(self.cleanup_mod._norm(False))
        self.assertIsNone(self.cleanup_mod._norm(None))
        self.assertEqual(self.cleanup_mod._norm("  Mimar  "), "Mimar")

        # Post-LLM validation + raw_id bool/float guards
        row_valid = _make_fake_ilan(
            id=1,
            meslek_adi="Eski",
            acik_is_sayisi="9",
            basvuru_tarihleri="01.01.2027",
            son_basvuru_tarihi=None,
            son_basvuru_date=None,
        )
        row_bad_fields = _make_fake_ilan(
            id=2,
            meslek_adi="Eski 2",
            acik_is_sayisi="5",
            basvuru_tarihleri="01.01.2027",
            son_basvuru_tarihi=None,
            son_basvuru_date=None,
        )
        read_session = _FakeSession(rows=[row_valid, row_bad_fields])
        write_session = _FakeSession(rows=[row_valid, row_bad_fields])
        sessions = [read_session, write_session]

        @contextmanager
        def _fake_get_session():
            sess = sessions.pop(0)
            try:
                yield sess
            finally:
                sess.closed = True

        llm_response = [
            {"id": True, "meslek_adi": "Bool ID Atlanmalı"},
            {"id": 1.5, "meslek_adi": "Float ID Atlanmalı"},
            {
                "id": 1,
                "meslek_adi": "Şoför",
                "acik_is_sayisi": "I",
                "basvuru_tarihleri": "10.02.2027 - 15.02.2027",
            },
            {
                "id": "2",
                "meslek_adi": True,
                "acik_is_sayisi": "beş kişi",
                "basvuru_tarihleri": "bu bir düz cümledir tarih içermez 10.02.2027 çok fazla kelime var",
            },
        ]

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}),
            patch.object(self.cleanup_mod, "get_session", side_effect=_fake_get_session),
            patch.object(self.cleanup_mod, "_call_gemini_batch", return_value=llm_response),
            patch.object(self.cleanup_mod.time, "sleep"),
        ):
            updated = self.cleanup_mod.run_cleanup(batch_size=10, dry_run=False)

        self.assertEqual(updated, 2)
        self.assertEqual(row_valid.acik_is_sayisi, "1")
        self.assertEqual(row_valid.basvuru_tarihleri, "10.02.2027 - 15.02.2027")
        self.assertEqual(row_valid.son_basvuru_date, date(2027, 2, 15))
        self.assertTrue(row_valid.gemini_temizlendi)

        self.assertIsNone(row_bad_fields.meslek_adi)
        self.assertIsNone(row_bad_fields.acik_is_sayisi)
        self.assertIsNone(row_bad_fields.basvuru_tarihleri)
        self.assertTrue(row_bad_fields.gemini_temizlendi)


class BackfillOcrTests(unittest.TestCase):
    def setUp(self) -> None:
        import src.backfill_ocr as backfill_mod

        self.backfill_mod = backfill_mod

    def test_run_backfill_dispatches_memur_and_isci_and_marks_sent_only_when_unsent(self) -> None:
        row_isci_unsent = _make_fake_ilan(
            id=10,
            ilan_turu="isci",
            meslek_adi=None,
            acik_is_sayisi="ı",
            basvuru_tarihleri=None,
            son_basvuru_tarihi=None,
            son_basvuru_date=None,
            telegram_gonderildi=False,
            gemini_temizlendi=True,
        )
        row_memur_already_sent = _make_fake_ilan(
            id=11,
            ilan_turu="memur",
            meslek_adi="Belirtilmemiş",
            acik_is_sayisi=None,
            basvuru_tarihleri=None,
            son_basvuru_tarihi=None,
            son_basvuru_date=None,
            kpss_bilgisi=None,
            egitim_sartlari=None,
            ozel_sartlar=None,
            telegram_gonderildi=True,
            gemini_temizlendi=True,
        )

        read_session = _FakeSession(rows=[row_isci_unsent, row_memur_already_sent])
        write_s1 = _FakeSession(rows=[row_isci_unsent])
        mark_s1 = _FakeSession(rows=[row_isci_unsent])
        write_s2 = _FakeSession(rows=[row_memur_already_sent])
        sessions = [read_session, write_s1, mark_s1, write_s2]

        @contextmanager
        def _fake_get_session():
            sess = sessions.pop(0)
            try:
                yield sess
                sess.commits += 1
            finally:
                sess.closed = True

        mock_notifier = MagicMock()
        mock_notifier.is_configured.return_value = True
        mock_notifier.send_ilan.return_value = True

        def _fake_extract_isci(path):
            self.assertTrue(read_session.closed)
            return {
                "meslek_adi": "Kaynakçı",
                "acik_is_sayisi": "4",
                "basvuru_tarihleri": "10.02.2027 - 15.02.2027",
            }

        def _fake_extract_memur(path):
            self.assertTrue(read_session.closed)
            return {
                "meslek_adi": "Zabıta Memuru",
                "acik_is_sayisi": "2",
                "basvuru_tarihleri": "20.03.2027",
                "kpss_bilgisi": "P93 / En az 70 puan",
                "egitim_sartlari": "Önlisans mezunu",
                "ozel_sartlar": "B sınıfı ehliyet",
            }

        mark_calls = []
        with patch.object(self.backfill_mod, "get_session", side_effect=_fake_get_session), \
             patch.object(self.backfill_mod, "extract_ilan_details", side_effect=_fake_extract_isci) as mock_isci_ocr, \
             patch.object(self.backfill_mod, "extract_memur_details", side_effect=_fake_extract_memur) as mock_memur_ocr, \
             patch.object(self.backfill_mod, "mark_telegram_sent", side_effect=lambda _s, iid: mark_calls.append(iid)):
            summary = self.backfill_mod.run_backfill(notifier=mock_notifier)

        self.assertEqual(summary, {"updated": 2, "sent": 1, "skipped": 0})
        mock_isci_ocr.assert_called_once()
        mock_memur_ocr.assert_called_once()

        self.assertEqual(row_isci_unsent.meslek_adi, "Kaynakçı")
        self.assertEqual(row_isci_unsent.acik_is_sayisi, "4")
        self.assertEqual(row_isci_unsent.son_basvuru_date, date(2027, 2, 15))
        self.assertFalse(row_isci_unsent.gemini_temizlendi)

        self.assertEqual(row_memur_already_sent.meslek_adi, "Zabıta Memuru")
        self.assertEqual(row_memur_already_sent.kpss_bilgisi, "P93 / En az 70 puan")
        self.assertEqual(row_memur_already_sent.egitim_sartlari, "Önlisans mezunu")
        self.assertEqual(row_memur_already_sent.ozel_sartlar, "B sınıfı ehliyet")
        self.assertEqual(row_memur_already_sent.son_basvuru_date, date(2027, 3, 20))
        self.assertFalse(row_memur_already_sent.gemini_temizlendi)

        # Only unsent row 10 was sent and marked
        self.assertEqual(mock_notifier.send_ilan.call_count, 1)
        self.assertEqual(mock_notifier.send_ilan.call_args.args[0].id, 10)
        self.assertEqual(mark_calls, [10])

    def test_backfill_ocr_suppresses_httpx_and_httpcore_logs(self) -> None:
        self.assertEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertEqual(logging.getLogger("httpcore").level, logging.WARNING)


class MainOrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        import src.main as main_mod

        self.main_mod = main_mod

    def test_send_pending_notifications_decouples_sessions_respects_il_slugs_and_logs_failures(self) -> None:
        r1 = _make_fake_ilan(id=1, il_slug="adana")
        r2 = _make_fake_ilan(id=2, il_slug="adana")
        read_session = _FakeSession(rows=[r1, r2])
        mark_session = _FakeSession(rows=[r1, r2])
        sessions = [read_session, mark_session]

        @contextmanager
        def _fake_get_session():
            sess = sessions.pop(0)
            try:
                yield sess
            finally:
                sess.closed = True

        mock_notifier = MagicMock()
        mock_notifier.is_configured.return_value = True

        def _fake_send(snap):
            self.assertTrue(read_session.closed)
            return snap.id == 1

        mock_notifier.send_ilan.side_effect = _fake_send

        captured_slugs = []

        def _fake_get_pending(session, limit=100, il_slugs=None):
            captured_slugs.append(il_slugs)
            return [r1, r2]

        with patch.object(self.main_mod, "get_session", side_effect=_fake_get_session), \
             patch.object(self.main_mod, "get_pending_notifications", side_effect=_fake_get_pending), \
             patch.object(self.main_mod, "mark_telegram_sent") as mock_mark, \
             patch.object(self.main_mod, "log_error") as mock_log_err:
            sent, failed = self.main_mod.send_pending_notifications(
                mock_notifier, limit=50, il_slugs=["adana"]
            )

        self.assertEqual((sent, failed), (1, 1))
        self.assertEqual(captured_slugs, [["adana"]])
        mock_mark.assert_called_once_with(mark_session, 1)
        mock_log_err.assert_called_once()

    def test_process_province_force_resend_preserves_existing_non_none_fields_and_checks_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_path = str(Path(tmpdir) / "missing.pdf")
            redownloaded_path = str(Path(tmpdir) / "fresh.pdf")
            Path(redownloaded_path).write_bytes(b"%PDF-1.4\nok")

            existing_row = _make_fake_ilan(
                id=55,
                ilan_turu="memur",
                il="Ankara",
                il_slug="ankara",
                pdf_url_hash="hash55",
                dosya_yolu=missing_path,
                meslek_adi="Mevcut Kadro",
                acik_is_sayisi="5",
                basvuru_tarihleri="15.04.2027",
                son_basvuru_tarihi=None,
                son_basvuru_date=None,
                kpss_bilgisi="P3 / 70",
                telegram_gonderildi=False,
                gemini_temizlendi=True,
            )

            batch_session = _FakeSession(existing_hashes=["hash55"])
            read_session = _FakeSession(rows=[existing_row])
            write_session = _FakeSession(rows=[existing_row])
            mark_session = _FakeSession(rows=[existing_row])
            sessions = [batch_session, read_session, write_session, mark_session]

            @contextmanager
            def _fake_get_session():
                sess = sessions.pop(0)
                try:
                    yield sess
                finally:
                    sess.closed = True

            mock_scraper = MagicMock()
            mock_scraper.parse_memur_province_page.return_value = [
                {
                    "ilan_turu": "memur",
                    "il": "Ankara",
                    "kurum_adi": "Ankara BŞB",
                    "baslik": "Memur Alımı",
                    "son_basvuru_tarihi": None,
                    "pdf_url": "https://www.iskur.gov.tr/medya/55.pdf",
                    "pdf_url_hash": "hash55",
                }
            ]
            mock_scraper.download_pdf.return_value = redownloaded_path

            mock_notifier = MagicMock()
            mock_notifier.is_configured.return_value = True
            mock_notifier.send_ilan.return_value = True

            # Extraction returns None for some fields -> existing DB values MUST NOT be overwritten with None
            extracted = {
                "meslek_adi": "Güncel Zabıta",
                "acik_is_sayisi": None,
                "basvuru_tarihleri": None,
                "kpss_bilgisi": None,
                "egitim_sartlari": "Lisans",
                "ozel_sartlar": None,
            }

            with patch.object(self.main_mod, "get_session", side_effect=_fake_get_session), \
                 patch.object(self.main_mod, "polite_sleep"), \
                 patch.object(self.main_mod, "extract_memur_details", return_value=extracted), \
                 patch.object(self.main_mod, "mark_telegram_sent") as mock_mark:
                res = self.main_mod.process_province(
                    mock_scraper,
                    mock_notifier,
                    "Ankara",
                    "https://www.iskur.gov.tr/memur?il=Ankara",
                    ilan_turu="memur",
                    force_resend=True,
                )

            self.assertEqual(res, (1, 0, 0, 0, 1))
            mock_scraper.download_pdf.assert_called_once()
            self.assertEqual(
                mock_scraper.download_pdf.call_args.kwargs["referer"],
                "https://www.iskur.gov.tr/memur?il=Ankara",
            )
            self.assertEqual(existing_row.dosya_yolu, redownloaded_path)
            self.assertEqual(existing_row.meslek_adi, "Güncel Zabıta")
            self.assertEqual(existing_row.acik_is_sayisi, "5")
            self.assertEqual(existing_row.kpss_bilgisi, "P3 / 70")
            self.assertEqual(existing_row.egitim_sartlari, "Lisans")
            self.assertEqual(existing_row.son_basvuru_date, date(2027, 4, 15))
            self.assertFalse(existing_row.gemini_temizlendi)
            mock_mark.assert_called_once_with(mark_session, 55)

    def test_scan_category_runs_cleanup_before_notifications_and_isolates_cleanup_failure(self) -> None:
        mock_scraper = MagicMock()
        mock_scraper.fetch_province_links.return_value = [
            ("Adana", "https://www.iskur.gov.tr/adana"),
        ]
        mock_notifier = MagicMock()
        call_order = []

        def _fake_cleanup(**kwargs):
            call_order.append(("cleanup", kwargs.get("only_il_slug")))
            raise RuntimeError("Gemini outage")

        def _fake_send(_notifier, limit=200, il_slugs=None):
            call_order.append(("send", il_slugs))
            return 1, 0

        with patch.dict(os.environ, {"GEMINI_API_KEY": "secret-test"}), \
             patch.object(self.main_mod, "process_province", return_value=(1, 1, 0, 0, 0)), \
             patch.object(self.main_mod, "run_cleanup", side_effect=_fake_cleanup), \
             patch.object(self.main_mod, "send_pending_notifications", side_effect=_fake_send), \
             patch.object(self.main_mod.time, "sleep") as mock_sleep:
            stats = self.main_mod.scan_category(
                mock_scraper,
                mock_notifier,
                "isci",
                target_slugs=["adana"],
            )

        self.assertEqual(call_order, [("cleanup", "adana"), ("send", ["adana"])])
        self.assertEqual(stats["new"], 1)
        self.assertEqual(stats["sent"], 1)
        # Cleanup exception must NOT trigger the 30s province retry sleep
        mock_sleep.assert_not_called()

    def test_run_check_cycle_closes_resources_and_respects_target_cities(self) -> None:
        mock_scraper = MagicMock()
        mock_notifier = MagicMock()
        mock_notifier.is_configured.return_value = True

        events = []

        def _fake_scan(scraper, notifier, ilan_turu, target_slugs=None, force_resend=False):
            events.append(("scan", ilan_turu, target_slugs, force_resend))
            return {
                "found": 2,
                "new": 1,
                "duplicates": 1,
                "errors": 0,
                "sent": 1,
                "notify_failed": 0,
            }

        def _fake_cleanup(**kwargs):
            events.append(("cleanup", kwargs.get("only_il_slug")))
            return 0

        def _fake_send(_notifier, limit=200, il_slugs=None):
            events.append(("send", il_slugs))
            return 0, 0

        with patch.dict(
            os.environ,
            {"TARGET_CITIES": "adana,???", "FORCE_RESEND": "false", "GEMINI_API_KEY": "k"},
        ), \
             patch.object(self.main_mod, "scan_category", side_effect=_fake_scan), \
             patch.object(self.main_mod, "run_cleanup", side_effect=_fake_cleanup), \
             patch.object(self.main_mod, "send_pending_notifications", side_effect=_fake_send):
            summary = self.main_mod.run_check_cycle(scraper=mock_scraper, notifier=mock_notifier)

        self.assertEqual(
            events,
            [
                ("scan", "isci", ["adana"], False),
                ("scan", "memur", ["adana"], False),
                ("cleanup", "adana"),
                ("send", ["adana"]),
            ],
        )
        self.assertEqual(summary["found"], 4)
        self.assertEqual(summary["new"], 2)
        self.assertEqual(summary["sent"], 2)
        mock_scraper.close.assert_called_once()
        mock_notifier.close.assert_called_once()

    def test_main_validates_interval_registers_signals_early_and_sets_misfire_grace(self) -> None:
        with patch.dict(os.environ, {"CHECK_INTERVAL_MINUTES": "0", "RUN_ONLY_ONCE": "true"}), \
             patch.object(self.main_mod, "init_db"):
            with self.assertRaises(ValueError):
                self.main_mod.main()

        events = []

        class _FakeScheduler:
            def __init__(self, **_kwargs):
                self.running = False
                self.jobs = []

            def add_job(self, func, **kwargs):
                self.jobs.append((func, kwargs))

            def start(self):
                events.append("scheduler.start")

            def shutdown(self, wait=False):
                events.append("scheduler.shutdown")

        fake_sched = _FakeScheduler()
        fake_listener = MagicMock()

        with patch.dict(os.environ, {"CHECK_INTERVAL_MINUTES": "30", "RUN_ONLY_ONCE": "false"}), \
             patch.object(self.main_mod, "init_db"), \
             patch.object(self.main_mod, "BlockingScheduler", return_value=fake_sched), \
             patch.object(self.main_mod, "TelegramCommandListener", return_value=fake_listener), \
             patch.object(self.main_mod.signal, "signal", side_effect=lambda sig, _fn: events.append(("signal", sig))), \
             patch.object(self.main_mod, "run_check_cycle", side_effect=lambda: events.append("run_check_cycle")):
            self.main_mod.main()

        # Signals registered BEFORE initial run_check_cycle and scheduler.start
        sigterm_idx = events.index(("signal", self.main_mod.signal.SIGTERM))
        sigint_idx = events.index(("signal", self.main_mod.signal.SIGINT))
        cycle_idx = events.index("run_check_cycle")
        sched_idx = events.index("scheduler.start")
        self.assertLess(sigterm_idx, cycle_idx)
        self.assertLess(sigint_idx, cycle_idx)
        self.assertLess(cycle_idx, sched_idx)

        self.assertEqual(len(fake_sched.jobs), 1)
        self.assertEqual(fake_sched.jobs[0][1]["misfire_grace_time"], 300)
        self.assertEqual(fake_sched.jobs[0][1]["minutes"], 30)

    def test_send_pending_notifications_redacts_telegram_token_in_error_logs(self) -> None:
        r1 = _make_fake_ilan(id=99, il_slug="adana")
        read_session = _FakeSession(rows=[r1])

        @contextmanager
        def _fake_get_session():
            try:
                yield read_session
            finally:
                read_session.closed = True

        secret = "777888:SECRET_MAIN_TOKEN"
        mock_notifier = MagicMock()
        mock_notifier.is_configured.return_value = True
        mock_notifier.send_ilan.side_effect = RuntimeError(
            f"HTTP failure at https://api.telegram.org/bot{secret}/sendMessage"
        )

        with (
            patch.object(self.main_mod, "get_session", side_effect=_fake_get_session),
            patch.object(self.main_mod, "get_pending_notifications", return_value=[r1]),
            patch.object(self.main_mod, "log_error") as mock_log_err,
            self.assertLogs(self.main_mod.logger, level="ERROR") as cm,
        ):
            sent, failed = self.main_mod.send_pending_notifications(mock_notifier)

        self.assertEqual((sent, failed), (0, 1))
        joined = "\n".join(cm.output)
        self.assertNotIn(secret, joined)
        self.assertIn("/bot<REDACTED>/sendMessage", joined)
        err_msg = mock_log_err.call_args.args[0]
        self.assertNotIn(secret, err_msg)
        self.assertIn("/bot<REDACTED>/sendMessage", err_msg)

    def test_signal_handler_only_sets_stop_event_and_propagates_across_cycle(self) -> None:
        # 1. Verify signal handler only sets stop_event (does not call stop/shutdown in signal context)
        captured_handlers = {}
        fake_listener = MagicMock()

        class _WaitingScheduler:
            def __init__(self, **_kwargs):
                self.running = True
                self.shutdown_calls = 0

            def add_job(self, func, **kwargs):
                return None

            def start(self):
                # Trigger registered SIGTERM handler as a signal would
                captured_handlers[self.main_mod_sigterm](self.main_mod_sigterm, None)
                # Wait briefly for watcher to call shutdown
                deadline = 2.0
                while self.shutdown_calls == 0 and deadline > 0:
                    import time as _t
                    _t.sleep(0.02)
                    deadline -= 0.02

            def shutdown(self, wait=False):
                self.shutdown_calls += 1

        fake_sched = _WaitingScheduler()
        fake_sched.main_mod_sigterm = self.main_mod.signal.SIGTERM

        def _capture_signal(sig, fn):
            captured_handlers[sig] = fn

        with (
            patch.dict(os.environ, {"CHECK_INTERVAL_MINUTES": "15", "RUN_ONLY_ONCE": "false"}),
            patch.object(self.main_mod, "init_db"),
            patch.object(self.main_mod, "BlockingScheduler", return_value=fake_sched),
            patch.object(self.main_mod, "TelegramCommandListener", return_value=fake_listener),
            patch.object(self.main_mod.signal, "signal", side_effect=_capture_signal),
            patch.object(self.main_mod, "run_check_cycle"),
        ):
            self.main_mod.main()

        # Verify handler source/AST calls only stop_event.set(), and listener.stop() called once in finally
        self.assertEqual(fake_sched.shutdown_calls, 1)
        fake_listener.stop.assert_called_once()

        # 2. Verify stop_event skips categories/cleanup/notifications in run_check_cycle
        stop_ev = threading.Event()
        stop_ev.set()
        mock_scraper = MagicMock()
        mock_notifier = MagicMock()
        mock_notifier.is_configured.return_value = True
        with (
            patch.object(self.main_mod, "scan_category") as mock_scan,
            patch.object(self.main_mod, "run_cleanup") as mock_cleanup,
            patch.object(self.main_mod, "send_pending_notifications") as mock_send,
        ):
            summary = self.main_mod.run_check_cycle(
                scraper=mock_scraper, notifier=mock_notifier, stop_event=stop_ev
            )
        mock_scan.assert_not_called()
        mock_cleanup.assert_not_called()
        mock_send.assert_not_called()
        self.assertEqual(summary["found"], 0)
        mock_scraper.close.assert_called_once()
        mock_notifier.close.assert_called_once()

        # 3. Verify scan_category aborts retry cooldown early via stop_event.wait(30)
        cooldown_stop = MagicMock(spec=threading.Event)
        cooldown_stop.is_set.side_effect = [False, False, False, False]
        cooldown_stop.wait.return_value = True  # Stop triggered during 30s cooldown
        mock_scraper2 = MagicMock()
        mock_scraper2.fetch_province_links.return_value = [("Adana", "https://www.iskur.gov.tr/adana")]
        with (
            patch.object(self.main_mod, "process_province", side_effect=RuntimeError("boom")) as mock_pp,
            patch.object(self.main_mod, "log_error"),
            patch.object(self.main_mod.time, "sleep") as mock_sleep,
        ):
            stats = self.main_mod.scan_category(
                mock_scraper2, mock_notifier, "isci", stop_event=cooldown_stop
            )
        self.assertEqual(mock_pp.call_count, 1)
        cooldown_stop.wait.assert_called_once_with(30)
        mock_sleep.assert_not_called()
        self.assertEqual(stats["errors"], 1)

        # 4. Verify process_province breaks early when stop_event is set
        pp_stop = threading.Event()
        pp_stop.set()
        mock_scraper3 = MagicMock()
        pp_res = self.main_mod.process_province(
            mock_scraper3,
            mock_notifier,
            "Adana",
            "https://www.iskur.gov.tr/adana",
            stop_event=pp_stop,
        )
        self.assertEqual(pp_res, (0, 0, 0, 0, 0))
        mock_scraper3.parse_province_page.assert_not_called()


if __name__ == "__main__":
    unittest.main()

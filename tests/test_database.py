import os
import types
import unittest
from datetime import date
from unittest.mock import MagicMock, patch

from tests._compat import has_module, install_stubs, restore_stubs

_STUB_SNAPSHOT = None
_USING_SQLA_STUB = False


def setUpModule() -> None:
    global _STUB_SNAPSHOT, _USING_SQLA_STUB
    if not has_module("sqlalchemy"):
        _STUB_SNAPSHOT = install_stubs("sqlalchemy")
        _USING_SQLA_STUB = True


def tearDownModule() -> None:
    if _STUB_SNAPSHOT is not None:
        restore_stubs(_STUB_SNAPSHOT)


class DatabaseUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        import src.database as db

        self.db = db
        self.db.reset_engine()

    def tearDown(self) -> None:
        self.db.reset_engine()

    def test_reexports_from_domain(self) -> None:
        from src import domain

        self.assertIs(self.db.compute_url_hash, domain.compute_url_hash)
        self.assertIs(self.db.compute_son_basvuru_date, domain.compute_son_basvuru_date)
        self.assertIs(self.db.slugify_city, domain.slugify_city)
        self.assertIs(self.db.slugify_tr, domain.slugify_tr)

    def test_get_database_url_uses_url_create_and_encodes_special_chars(self) -> None:
        env = {
            "POSTGRES_USER": "iskur_user",
            "POSTGRES_PASSWORD": "p@ss:w/rd?#%1",
            "POSTGRES_DB": "iskur_db",
            "POSTGRES_HOST": "db",
            "POSTGRES_PORT": "5432",
        }
        with patch.dict(os.environ, env, clear=True):
            url = self.db.get_database_url()
            self.assertEqual(url.password, "p@ss:w/rd?#%1")
            rendered = url.render_as_string(hide_password=False)
            self.assertIn("p%40ss%3Aw%2Frd%3F%23%251", rendered)
            self.assertTrue(rendered.startswith("postgresql+psycopg2://"))

        with patch.dict(os.environ, {"DATABASE_URL": "sqlite:///custom.db"}, clear=True):
            self.assertEqual(self.db.get_database_url(), "sqlite:///custom.db")

    def test_lazy_engine_and_pep562_getattr(self) -> None:
        fake_engine = MagicMock()
        fake_engine.dialect.name = "postgresql"
        with patch.object(self.db, "create_engine", return_value=fake_engine) as mock_create:
            self.db.configure_database("postgresql+psycopg2://u:p@localhost:5432/d")
            self.assertEqual(mock_create.call_count, 0)

            eng = self.db.engine  # PEP 562 lazy lookup
            self.assertIs(eng, fake_engine)
            self.assertEqual(mock_create.call_count, 1)

            # Cached on subsequent calls
            self.assertIs(self.db.get_engine(), fake_engine)
            self.assertEqual(mock_create.call_count, 1)

            self.db.reset_engine()
            fake_engine.dispose.assert_called_once()

        with self.assertRaises(AttributeError):
            _ = self.db.non_existent_attr  # noqa: B018

    def test_create_ilan_truncates_bounded_fields_and_sets_derived_fields(self) -> None:
        session = MagicMock()
        payload = {
            "ilan_turu": "x" * 30,
            "il": "Şanlıurfa" + ("A" * 120),
            "ilce": "B" * 150,
            "kurum_adi": "C" * 600,
            "baslik": "Başlık",
            "yayin_tarihi": "D" * 80,
            "son_basvuru_tarihi": "25.08.2026 " + ("E" * 60),
            "meslek_adi": "M" * 600,
            "acik_is_sayisi": "9" * 80,
            "basvuru_tarihleri": "F" * 150,
            "kpss_bilgisi": "K" * 250,
            "pdf_url": "https://www.iskur.gov.tr/test.pdf",
            "pdf_url_hash": "h" * 80,
        }
        ilan = self.db.create_ilan(session, payload)
        session.add.assert_called_once_with(ilan)
        session.flush.assert_called_once()

        self.assertEqual(len(ilan.ilan_turu), 20)
        self.assertEqual(len(ilan.il), 100)
        self.assertLessEqual(len(ilan.il_slug), 40)
        self.assertTrue(ilan.il_slug.startswith("sanliurfa"))
        self.assertEqual(len(ilan.ilce), 100)
        self.assertEqual(len(ilan.kurum_adi), 500)
        self.assertEqual(len(ilan.yayin_tarihi), 50)
        self.assertEqual(len(ilan.son_basvuru_tarihi), 50)
        self.assertEqual(ilan.son_basvuru_date, date(2026, 8, 25))
        self.assertEqual(len(ilan.meslek_adi), 500)
        self.assertEqual(len(ilan.acik_is_sayisi), 50)
        self.assertEqual(len(ilan.basvuru_tarihleri), 120)
        self.assertEqual(len(ilan.kpss_bilgisi), 200)
        self.assertEqual(len(ilan.pdf_url_hash), 64)

    def test_get_pending_notifications_empty_il_slugs_returns_empty(self) -> None:
        session = MagicMock()
        result = self.db.get_pending_notifications(session, il_slugs=[])
        self.assertEqual(result, [])
        session.execute.assert_not_called()

        session.execute.return_value.scalars.return_value.all.return_value = ["row1"]
        result2 = self.db.get_pending_notifications(session, il_slugs=["istanbul"])
        self.assertEqual(result2, ["row1"])
        session.execute.assert_called_once()

    def test_init_db_postgresql_uses_advisory_xact_lock_in_transaction(self) -> None:
        executed_sql = []
        fake_conn = MagicMock()

        def _capture_execute(stmt, *args, **kwargs):
            executed_sql.append(str(stmt))
            return types.SimpleNamespace(all=lambda: [])

        fake_conn.execute.side_effect = _capture_execute
        fake_ctx = MagicMock()
        fake_ctx.__enter__.return_value = fake_conn
        fake_ctx.__exit__.return_value = False

        fake_engine = MagicMock()
        fake_engine.dialect.name = "postgresql"
        fake_engine.begin.return_value = fake_ctx

        with patch.object(self.db, "get_engine", return_value=fake_engine), patch.object(
            self.db.Base.metadata, "create_all"
        ) as mock_create_all:
            self.db.init_db()

        mock_create_all.assert_called_once_with(bind=fake_conn)
        self.assertTrue(any("pg_advisory_xact_lock(74829104)" in s for s in executed_sql))
        self.assertTrue(any("son_basvuru_date" in s for s in executed_sql))
        self.assertTrue(any("il_slug" in s for s in executed_sql))

    def test_orm_event_listeners_sync_slug_and_date(self) -> None:
        ilan = self.db.Ilan(
            il="İstanbul",
            baslik="Test",
            son_basvuru_tarihi="22 Aralık 2026",
            pdf_url="https://www.iskur.gov.tr/a.pdf",
            pdf_url_hash="abc",
        )
        self.db._sync_ilan_before_insert(None, None, ilan)
        self.assertEqual(ilan.il_slug, "istanbul")
        self.assertEqual(ilan.son_basvuru_date, date(2026, 12, 22))

        ilan.il = "Şanlıurfa"
        ilan.son_basvuru_tarihi = "10.01.2027"
        self.db._sync_ilan_before_update(None, None, ilan)
        self.assertEqual(ilan.il_slug, "sanliurfa")
        self.assertEqual(ilan.son_basvuru_date, date(2027, 1, 10))

    def test_log_error_redacts_telegram_token_in_db_and_fallback_warning(self) -> None:
        captured_entries = []

        class _FakeLogSession:
            def add(self, entry):
                captured_entries.append(entry)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        secret_token = "123456:SECRET_BOT_TOKEN"
        with patch.object(self.db, "get_session", return_value=_FakeLogSession()):
            self.db.log_error(
                f"HTTP error at https://api.telegram.org/bot{secret_token}/sendMessage",
                url=f"https://api.telegram.org/bot{secret_token}/getUpdates?offset=1",
                il="Ankara",
            )

        self.assertEqual(len(captured_entries), 1)
        entry = captured_entries[0]
        self.assertNotIn(secret_token, entry.hata_mesaji)
        self.assertIn("/bot<REDACTED>/sendMessage", entry.hata_mesaji)
        self.assertNotIn(secret_token, entry.url)
        self.assertIn("/bot<REDACTED>/getUpdates?offset=1", entry.url)

        with patch.object(
            self.db,
            "get_session",
            side_effect=RuntimeError(
                f"DB down while logging https://api.telegram.org/bot{secret_token}/sendMessage"
            ),
        ):
            with self.assertLogs(self.db.logger, level="WARNING") as cm:
                self.db.log_error("hata")

        joined_logs = "\n".join(cm.output)
        self.assertNotIn(secret_token, joined_logs)
        self.assertIn("/bot<REDACTED>/sendMessage", joined_logs)


@unittest.skipUnless(has_module("sqlalchemy"), "SQLAlchemy required for live SQLite round-trip tests")
class DatabaseSQLiteIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        import src.database as db

        self.db = db
        self.db.configure_database("sqlite:///:memory:")
        self.db.init_db()

    def tearDown(self) -> None:
        self.db.reset_engine()

    def test_single_unique_index_on_pdf_url_hash(self) -> None:
        unique_hash_indexes = [
            idx
            for idx in self.db.Ilan.__table__.indexes
            if idx.unique and [c.name for c in idx.columns] == ["pdf_url_hash"]
        ]
        self.assertEqual(len(unique_hash_indexes), 1)
        self.assertEqual(unique_hash_indexes[0].name, "ix_ilanlar_pdf_url_hash")

    def test_crud_and_event_listeners_round_trip(self) -> None:
        with self.db.get_session() as session:
            i1 = self.db.create_ilan(
                session,
                {
                    "ilan_turu": "isci",
                    "il": "İstanbul",
                    "baslik": "Test 1",
                    "son_basvuru_tarihi": "20.09.2026",
                    "pdf_url": "https://www.iskur.gov.tr/1.pdf",
                    "pdf_url_hash": self.db.compute_url_hash("https://www.iskur.gov.tr/1.pdf"),
                },
            )
            self.assertEqual(i1.il_slug, "istanbul")
            self.assertEqual(i1.son_basvuru_date, date(2026, 9, 20))

            # Direct Ilan(...) instantiation triggers before_insert listener
            direct = self.db.Ilan(
                il="Şanlıurfa",
                baslik="Direct",
                basvuru_tarihleri="01.10.2026 - 15 Ekim 2026",
                pdf_url="https://www.iskur.gov.tr/2.pdf",
                pdf_url_hash=self.db.compute_url_hash("https://www.iskur.gov.tr/2.pdf"),
            )
            session.add(direct)
            session.flush()
            self.assertEqual(direct.il_slug, "sanliurfa")
            self.assertEqual(direct.son_basvuru_date, date(2026, 10, 15))

        with self.db.get_session() as session:
            pending_ist = self.db.get_pending_notifications(session, il_slugs=["istanbul"])
            self.assertEqual(len(pending_ist), 1)
            self.assertEqual(pending_ist[0].il, "İstanbul")

            self.db.mark_telegram_sent(session, pending_ist[0].id)
            self.assertEqual(self.db.get_pending_notifications(session, il_slugs=["istanbul"]), [])
            self.assertTrue(
                self.db.ilan_exists(
                    session, self.db.compute_url_hash("https://www.iskur.gov.tr/1.pdf")
                )
            )

            # Updating fields triggers before_update listener
            target = session.get(self.db.Ilan, direct.id)
            target.il = "Gümüşhane"
            target.basvuru_tarihleri = "01.11.2026 - 20 Kasım 2026"
            session.flush()
            self.assertEqual(target.il_slug, "gumushane")
            self.assertEqual(target.son_basvuru_date, date(2026, 11, 20))

    def test_init_db_backfills_missing_slug_and_date(self) -> None:
        from sqlalchemy import text

        eng = self.db.get_engine()
        with eng.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO ilanlar (
                        ilan_turu, il, il_slug, baslik, son_basvuru_tarihi, son_basvuru_date,
                        pdf_url, pdf_url_hash, telegram_gonderildi, gemini_temizlendi, olusturulma_zamani
                    ) VALUES (
                        'memur', 'Ağrı', NULL, 'Eski Kayıt', '22 Aralık 2026', NULL,
                        'https://www.iskur.gov.tr/old.pdf', 'oldhash123', 0, 0, CURRENT_TIMESTAMP
                    )
                    """
                )
            )

        self.db.init_db()

        with self.db.get_session() as session:
            row = session.execute(
                self.db.select(self.db.Ilan).where(self.db.Ilan.pdf_url_hash == "oldhash123")
            ).scalar_one()
            self.assertEqual(row.il_slug, "agri")
            self.assertEqual(row.son_basvuru_date, date(2026, 12, 22))


if __name__ == "__main__":
    unittest.main()

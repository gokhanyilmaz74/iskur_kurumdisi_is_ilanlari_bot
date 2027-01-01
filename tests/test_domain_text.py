import ast
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfoNotFoundError

from src import domain
from src.domain import (
    TURKISH_CHAR_MAP,
    compute_son_basvuru_date,
    compute_url_hash,
    is_listing_active,
    parse_deadline_date,
    slugify_city,
    slugify_tr,
    today_tr,
)
from src.text_utils import clean_kurum_adi, redact_telegram_token, tr_lower, tr_title_case, tr_upper


class DomainModuleTests(unittest.TestCase):
    def test_domain_has_only_stdlib_imports(self) -> None:
        src_path = Path(__file__).resolve().parent.parent / "src" / "domain.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        imported_roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
        self.assertNotIn("src", imported_roots)
        allowed = {"hashlib", "re", "unicodedata", "datetime", "zoneinfo", "typing"}
        self.assertTrue(imported_roots.issubset(allowed), f"Unexpected imports: {imported_roots - allowed}")

    def test_turkish_char_map(self) -> None:
        self.assertEqual("çÇğĞıİöÖşŞüÜ".translate(TURKISH_CHAR_MAP), "cCgGiIoOsSuU")

    def test_slugify_tr_and_fallback(self) -> None:
        self.assertEqual(slugify_tr("İstanbul"), "istanbul")
        self.assertEqual(slugify_tr("Şanlıurfa"), "sanliurfa")
        self.assertEqual(slugify_tr("Ağrı"), "agri")
        self.assertEqual(slugify_tr("Gümüşhane"), "gumushane")
        self.assertEqual(slugify_tr("Çanakkale / Ödemiş"), "canakkale_odemis")
        self.assertEqual(slugify_tr(""), "ilan")
        self.assertEqual(slugify_tr("???"), "ilan")
        self.assertEqual(slugify_tr("---"), "ilan")
        self.assertEqual(slugify_tr("Kahramanmaraş Büyükşehir", max_len=12), "kahramanmara")
        self.assertEqual(slugify_tr("Kahramanmaraş Büyükşehir", max_len=14), "kahramanmaras")

    def test_slugify_city_rejects_empty_and_punctuation_only(self) -> None:
        self.assertEqual(slugify_city("İstanbul"), "istanbul")
        self.assertEqual(slugify_city("  Şanlıurfa  "), "sanliurfa")
        self.assertEqual(slugify_city("KAHRAMANMARAŞ"), "kahramanmaras")
        self.assertIsNone(slugify_city(None))
        self.assertIsNone(slugify_city(""))
        self.assertIsNone(slugify_city("   "))
        self.assertIsNone(slugify_city("???"))
        self.assertIsNone(slugify_city("---"))

    def test_compute_url_hash(self) -> None:
        h1 = compute_url_hash("https://www.iskur.gov.tr/test.pdf")
        h2 = compute_url_hash("  https://www.iskur.gov.tr/test.pdf  ")
        self.assertEqual(len(h1), 64)
        self.assertEqual(h1, h2)

    def test_today_tr_with_fallback(self) -> None:
        d = today_tr()
        self.assertIsInstance(d, date)

        fixed_utc = datetime(2026, 6, 15, 22, 30, tzinfo=timezone.utc)

        class _FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is not None:
                    return fixed_utc.astimezone(tz)
                return fixed_utc.replace(tzinfo=None)

        with patch.object(domain, "ZoneInfo", side_effect=ZoneInfoNotFoundError("no tzdata")), patch.object(
            domain, "datetime", _FakeDateTime
        ):
            # 22:30 UTC is 01:30 next day in UTC+3
            self.assertEqual(today_tr(), date(2026, 6, 16))

    def test_parse_deadline_date_numeric_and_turkish_months(self) -> None:
        self.assertEqual(parse_deadline_date("5.1.2026"), date(2026, 1, 5))
        self.assertEqual(parse_deadline_date("05/01/2026"), date(2026, 1, 5))
        self.assertEqual(parse_deadline_date("15-03-2026"), date(2026, 3, 15))

        self.assertEqual(parse_deadline_date("22 Aralık 2026"), date(2026, 12, 22))
        self.assertEqual(parse_deadline_date("5 ŞUBAT 2026"), date(2026, 2, 5))
        self.assertEqual(parse_deadline_date("1 Ağustos 2026"), date(2026, 8, 1))
        self.assertEqual(parse_deadline_date("19 Eylül 2026"), date(2026, 9, 19))
        self.assertEqual(parse_deadline_date("10 Kasım 2026"), date(2026, 11, 10))
        self.assertEqual(parse_deadline_date("29 Mayıs 2026"), date(2026, 5, 29))
        self.assertEqual(parse_deadline_date("15 EKİM 2026"), date(2026, 10, 15))
        self.assertEqual(parse_deadline_date("3 NİSAN 2026"), date(2026, 4, 3))

        # ASCII-folded variants
        self.assertEqual(parse_deadline_date("22 Aralik 2026"), date(2026, 12, 22))
        self.assertEqual(parse_deadline_date("5 Subat 2026"), date(2026, 2, 5))
        self.assertEqual(parse_deadline_date("1 Agustos 2026"), date(2026, 8, 1))
        self.assertEqual(parse_deadline_date("19 Eylul 2026"), date(2026, 9, 19))
        self.assertEqual(parse_deadline_date("10 Kasim 2026"), date(2026, 11, 10))
        self.assertEqual(parse_deadline_date("29 Mayis 2026"), date(2026, 5, 29))

    def test_parse_deadline_date_positional_last_date_and_invalid_dates(self) -> None:
        self.assertEqual(parse_deadline_date("01.02.2026 - 15.02.2026"), date(2026, 2, 15))
        self.assertEqual(parse_deadline_date("22 Aralık 2026 - 05.01.2027"), date(2027, 1, 5))
        self.assertEqual(parse_deadline_date("05.01.2026 - 22 Aralık 2026"), date(2026, 12, 22))
        self.assertEqual(
            parse_deadline_date("Başlangıç: 10.05.2026, Son Başvuru: 31 Mayıs 2026"),
            date(2026, 5, 31),
        )
        self.assertIsNone(parse_deadline_date("31.02.2026"))
        self.assertEqual(parse_deadline_date("01.02.2026 - 31.02.2026"), date(2026, 2, 1))
        self.assertIsNone(parse_deadline_date(None))
        self.assertIsNone(parse_deadline_date(""))
        self.assertIsNone(parse_deadline_date("Tarih belirtilmemiştir"))

    def test_compute_son_basvuru_date_and_is_listing_active(self) -> None:
        self.assertEqual(
            compute_son_basvuru_date("15.05.2026", "01.05.2026 - 10.05.2026"),
            date(2026, 5, 15),
        )
        self.assertEqual(
            compute_son_basvuru_date(None, "01.05.2026 - 10 Mayıs 2026"),
            date(2026, 5, 10),
        )
        self.assertIsNone(compute_son_basvuru_date(None, "belirtilmemiş"))

        ref_today = date(2026, 5, 10)
        self.assertTrue(
            is_listing_active(SimpleNamespace(son_basvuru_date=date(2026, 5, 10)), today=ref_today)
        )
        self.assertFalse(
            is_listing_active(SimpleNamespace(son_basvuru_date=date(2026, 5, 9)), today=ref_today)
        )
        self.assertTrue(
            is_listing_active(
                SimpleNamespace(
                    son_basvuru_date=None,
                    son_basvuru_tarihi=None,
                    basvuru_tarihleri="01.05.2026 - 12 Mayıs 2026",
                ),
                today=ref_today,
            )
        )
        self.assertTrue(
            is_listing_active(
                SimpleNamespace(son_basvuru_date=None, son_basvuru_tarihi=None, basvuru_tarihleri=None),
                today=ref_today,
            )
        )


class TextUtilsTests(unittest.TestCase):
    def test_tr_lower_and_upper(self) -> None:
        self.assertEqual(tr_lower("İSTANBUL ISPARTA"), "istanbul ısparta")
        self.assertEqual(tr_upper("istanbul ısparta"), "İSTANBUL ISPARTA")

    def test_tr_title_case_conjunctions_abbreviations_and_circumflex(self) -> None:
        self.assertEqual(
            tr_title_case("T.C. İSTANBUL BÜYÜKŞEHİR BELEDİYESİ VE İSKİ"),
            "T.C. İstanbul Büyükşehir Belediyesi ve İski",
        )
        self.assertEqual(
            tr_title_case("VE TİCARET A.Ş. İLE LTD. ŞTİ."),
            "Ve Ticaret A.Ş. ile LTD. ŞTİ.",
        )
        # Circumflex characters (ÂâÎîÛû) must be recognized inside token core, not punctuation
        self.assertEqual(tr_title_case("ÂLİM"), "Âlim")
        self.assertEqual(tr_title_case("İDARÎ İŞLER VE MİLLÎ EĞİTİM"), "İdarî İşler ve Millî Eğitim")
        self.assertEqual(tr_title_case("(KÂTİP), MAHKÛM!"), "(Kâtip), Mahkûm!")

    def test_clean_kurum_adi(self) -> None:
        self.assertEqual(clean_kurum_adi(None), "-")
        self.assertEqual(
            clean_kurum_adi("İstanbul Zeytinburnu Belediyesi Zabıta Memuru Alım İlanı 13.01.2026"),
            "İstanbul Zeytinburnu Belediyesi",
        )
        self.assertEqual(
            clean_kurum_adi("KADIKÖY BELEDİYESİ PERSONEL A.Ş."),
            "Kadıköy Belediyesi Personel A.Ş.",
        )
        # Mixed-case preserves original casing
        self.assertEqual(
            clean_kurum_adi("Boğaziçi Üniversitesi Rektörlüğü"),
            "Boğaziçi Üniversitesi Rektörlüğü",
        )

    def test_redact_telegram_token(self) -> None:
        self.assertEqual(redact_telegram_token(None), "")
        self.assertEqual(redact_telegram_token(""), "")
        self.assertEqual(
            redact_telegram_token("https://api.telegram.org/bot123456:ABC-xyz_9/sendMessage"),
            "https://api.telegram.org/bot<REDACTED>/sendMessage",
        )
        self.assertEqual(
            redact_telegram_token(
                "RequestError for url 'https://api.telegram.org/bot999:tok/getUpdates?offset=5'"
            ),
            "RequestError for url 'https://api.telegram.org/bot<REDACTED>/getUpdates?offset=5'",
        )
        multi = (
            "first=https://api.telegram.org/bot111:AAA/sendMessage "
            "second=https://api.telegram.org/bot222:BBB/getUpdates"
        )
        self.assertEqual(
            redact_telegram_token(multi),
            "first=https://api.telegram.org/bot<REDACTED>/sendMessage "
            "second=https://api.telegram.org/bot<REDACTED>/getUpdates",
        )


if __name__ == "__main__":
    unittest.main()

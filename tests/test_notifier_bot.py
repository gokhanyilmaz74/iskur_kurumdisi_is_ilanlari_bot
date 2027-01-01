import logging
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests._compat import has_module, install_stubs, restore_stubs

_STUB_SNAPSHOT = None


def setUpModule() -> None:
    global _STUB_SNAPSHOT
    missing = [m for m in ("httpx", "tenacity", "sqlalchemy") if not has_module(m)]
    if missing:
        _STUB_SNAPSHOT = install_stubs(*missing)


def tearDownModule() -> None:
    if _STUB_SNAPSHOT is not None:
        restore_stubs(_STUB_SNAPSHOT)


def _make_ilan(**overrides) -> SimpleNamespace:
    defaults = {
        "id": 1,
        "ilan_turu": "isci",
        "il": "Ankara",
        "ilce": "Çankaya",
        "kurum_adi": "ÇANKAYA BELEDİYE BAŞKANLIĞI",
        "baslik": "Çankaya Belediye Başkanlığı İlanı",
        "yayin_tarihi": "01.01.2027",
        "son_basvuru_tarihi": "20.01.2027",
        "son_basvuru_date": None,
        "meslek_adi": "Büro İşçisi",
        "acik_is_sayisi": "3",
        "basvuru_tarihleri": "01.01.2027 - 20.01.2027",
        "kpss_bilgisi": None,
        "pdf_url": "https://www.iskur.gov.tr/media/test.pdf",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TelegramNotifierTests(unittest.TestCase):
    def setUp(self) -> None:
        import httpx
        import src.notifier as notifier_mod

        self.httpx = httpx
        self.notifier_mod = notifier_mod

    def test_format_ilan_caption_isci_and_memur_templates(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}):
            notifier = self.notifier_mod.TelegramNotifier()
        try:
            isci = _make_ilan(
                ilan_turu="isci",
                meslek_adi="• Şoför (2)\n• Temizlik İşçisi (3)",
                kurum_adi="ANKARA BÜYÜKŞEHİR BELEDİYESİ",
            )
            caption_isci = notifier.format_ilan_caption(isci)
            self.assertEqual(caption_isci, notifier._format_caption(isci))
            self.assertTrue(caption_isci.startswith("📢 <b>İŞKUR Kurumdışı İşçi İlanı</b>"))
            self.assertIn("📌 <b>Kadro / Pozisyon:</b>\n• Şoför (2)\n• Temizlik İşçisi (3)", caption_isci)
            self.assertNotIn("🎓 <b>KPSS:</b>", caption_isci)
            self.assertIn(
                '🔗 <b>İlan Bağlantısı:</b> <a href="https://www.iskur.gov.tr/media/test.pdf">İlan Bağlantısı</a>',
                caption_isci,
            )

            memur = _make_ilan(
                ilan_turu="memur",
                kpss_bilgisi="KPSS P3 en az 70 puan",
                meslek_adi="Zabıta Memuru",
                pdf_url="https://www.iskur.gov.tr/media/memur.pdf?a=1&b=2",
            )
            caption_memur = notifier.format_ilan_caption(memur)
            self.assertTrue(caption_memur.startswith("🏛 <b>İŞKUR Kamu Memur Alım İlanı</b>"))
            self.assertIn("🎓 <b>KPSS:</b> KPSS P3 en az 70 puan", caption_memur)
            self.assertIn(
                '<a href="https://www.iskur.gov.tr/media/memur.pdf?a=1&amp;b=2">İlan Bağlantısı</a>',
                caption_memur,
            )
        finally:
            notifier.close()

    def test_format_ilan_caption_html_safe_truncation_preserves_entities_and_link(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}):
            notifier = self.notifier_mod.TelegramNotifier()
        try:
            # Repeat '&' and '<' heavily so escaped length far exceeds raw length
            heavy_positions = "\n".join(
                f"• Pozisyon & Birim <{idx}>" for idx in range(250)
            )
            ilan = _make_ilan(
                ilan_turu="memur",
                kurum_adi="Kurum & Test <Başkanlığı> " * 5,
                meslek_adi=heavy_positions,
                kpss_bilgisi="KPSS P3 >= 65",
            )
            caption = notifier.format_ilan_caption(ilan)
            self.assertLessEqual(len(caption), 4000)
            self.assertTrue(
                caption.endswith(
                    '🔗 <b>İlan Bağlantısı:</b> <a href="https://www.iskur.gov.tr/media/test.pdf">İlan Bağlantısı</a>'
                )
            )
            # Must never slice inside an HTML entity like &amp; or &lt;
            tail_before_counts = caption.split("👥 <b>Alım Sayısı:</b>")[0]
            last_amp = tail_before_counts.rfind("&")
            if last_amp != -1:
                self.assertIn(";", tail_before_counts[last_amp : last_amp + 6])
        finally:
            notifier.close()

    def test_reuses_shared_client_and_closes(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}):
            notifier = self.notifier_mod.TelegramNotifier()
        mock_client = MagicMock()
        ok_resp = self.httpx.Response(200, json_data={"ok": True})
        mock_client.post.return_value = ok_resp
        notifier._client = mock_client

        with patch.object(self.notifier_mod.time, "sleep"):
            self.assertTrue(notifier.send_ilan(_make_ilan(id=10)))
            self.assertTrue(notifier.send_ilan(_make_ilan(id=11)))

        self.assertEqual(mock_client.post.call_count, 2)
        payload = mock_client.post.call_args.kwargs["json"]
        self.assertTrue(payload["disable_web_page_preview"])
        self.assertEqual(payload["parse_mode"], "HTML")

        notifier.close()
        mock_client.close.assert_called_once()

    def test_post_message_retries_429_respecting_retry_after_capped_at_30s(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}):
            notifier = self.notifier_mod.TelegramNotifier()
        try:
            resp_429_short = self.httpx.Response(
                429, json_data={"ok": False, "parameters": {"retry_after": 7}}
            )
            resp_429_huge = self.httpx.Response(
                429, json_data={"ok": False, "parameters": {"retry_after": 120}}
            )
            resp_200 = self.httpx.Response(200, json_data={"ok": True})

            mock_client = MagicMock()
            mock_client.post.side_effect = [resp_429_short, resp_429_huge, resp_200]
            notifier._client = mock_client

            with patch.object(self.notifier_mod.time, "sleep") as mock_sleep:
                res = notifier._post_message({"chat_id": "123", "text": "hi"})

            self.assertEqual(res.status_code, 200)
            self.assertEqual(mock_client.post.call_count, 3)
            self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [7.0, 30.0])
        finally:
            notifier.close()

    def test_post_message_retries_503_and_request_error(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}):
            notifier = self.notifier_mod.TelegramNotifier()
        try:
            resp_503 = self.httpx.Response(503, text="Service Unavailable")
            resp_200 = self.httpx.Response(200, json_data={"ok": True})

            mock_client = MagicMock()
            mock_client.post.side_effect = [
                self.httpx.RequestError("network drop"),
                resp_503,
                resp_200,
            ]
            notifier._client = mock_client

            with patch.object(self.notifier_mod.time, "sleep") as mock_sleep:
                res = notifier._post_message({"chat_id": "123", "text": "hi"})

            self.assertEqual(res.status_code, 200)
            self.assertEqual(mock_client.post.call_count, 3)
            self.assertEqual(mock_sleep.call_count, 2)
        finally:
            notifier.close()

    def test_send_ilan_returns_false_when_unconfigured_or_api_error(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}):
            unconfigured = self.notifier_mod.TelegramNotifier()
        try:
            self.assertFalse(unconfigured.send_ilan(_make_ilan()))
        finally:
            unconfigured.close()

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}):
            notifier = self.notifier_mod.TelegramNotifier()
        try:
            mock_client = MagicMock()
            mock_client.post.return_value = self.httpx.Response(400, json_data={"ok": False})
            notifier._client = mock_client
            self.assertFalse(notifier.send_ilan(_make_ilan()))
        finally:
            notifier.close()

    def test_httpx_and_httpcore_loggers_suppressed_to_warning(self) -> None:
        self.assertEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertEqual(logging.getLogger("httpcore").level, logging.WARNING)

    def test_notifier_redacts_telegram_token_in_error_and_retry_logs(self) -> None:
        secret = "987654:SECRET_NOTIFIER_TOKEN"
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": secret, "TELEGRAM_CHAT_ID": "123"}):
            notifier = self.notifier_mod.TelegramNotifier()
        try:
            req_err = self.httpx.RequestError(
                f"Client error for url 'https://api.telegram.org/bot{secret}/sendMessage'"
            )
            mock_client = MagicMock()
            mock_client.post.side_effect = [
                req_err,
                self.httpx.Response(
                    400,
                    text=f"Bad request https://api.telegram.org/bot{secret}/sendMessage",
                ),
            ]
            notifier._client = mock_client

            with (
                patch.object(self.notifier_mod.time, "sleep"),
                self.assertLogs(self.notifier_mod.logger, level="WARNING") as cm,
            ):
                self.assertFalse(notifier.send_ilan(_make_ilan(id=77)))

            joined = "\n".join(cm.output)
            self.assertNotIn(secret, joined)
            self.assertIn("/bot<REDACTED>/sendMessage", joined)

            mock_client.post.side_effect = self.httpx.RequestError(
                f"Fatal url 'https://api.telegram.org/bot{secret}/sendMessage'"
            )
            with (
                patch.object(self.notifier_mod.time, "sleep"),
                self.assertLogs(self.notifier_mod.logger, level="ERROR") as cm_err,
            ):
                self.assertFalse(notifier.send_ilan(_make_ilan(id=78)))

            joined_err = "\n".join(cm_err.output)
            self.assertNotIn(secret, joined_err)
            self.assertIn("/bot<REDACTED>/sendMessage", joined_err)
        finally:
            notifier.close()

    def test_format_ilan_caption_utf16_limits_emojis_and_oversized_url(self) -> None:
        self.assertEqual(self.notifier_mod._utf16_len("abc"), 3)
        self.assertEqual(self.notifier_mod._utf16_len("😀🏛"), 4)

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}):
            notifier = self.notifier_mod.TelegramNotifier()
        try:
            # Non-BMP emojis count as 2 UTF-16 code units each
            emoji_ilan = _make_ilan(
                ilan_turu="memur",
                kurum_adi="Kurum " + ("😀" * 1200),
                meslek_adi="Kadro & <Birim> " + ("🏛" * 1500),
                kpss_bilgisi="KPSS " + ("🎓" * 150),
            )
            emoji_caption = notifier.format_ilan_caption(emoji_ilan)
            self.assertLessEqual(self.notifier_mod._utf16_len(emoji_caption), 4000)
            self.assertEqual(emoji_caption.count("<b>"), emoji_caption.count("</b>"))
            self.assertIn("İlan Bağlantısı</a>", emoji_caption)

            # Oversized pdf_url must stay <= 4096 UTF-16 units with balanced HTML tags/entities
            huge_url = "https://www.iskur.gov.tr/medya/" + ("a&b/" * 1100) + "doc.pdf"
            url_ilan = _make_ilan(
                ilan_turu="memur",
                il="İstanbul",
                ilce="Çankaya",
                kpss_bilgisi="KPSS P3 70",
                pdf_url=huge_url,
            )
            url_caption = notifier.format_ilan_caption(url_ilan)
            self.assertLessEqual(self.notifier_mod._utf16_len(url_caption), 4096)
            self.assertEqual(url_caption.count("<b>"), url_caption.count("</b>"))
            self.assertEqual(url_caption.count("<a "), url_caption.count("</a>"))
            last_amp = url_caption.rfind("&")
            if last_amp != -1:
                self.assertIn(";", url_caption[last_amp : last_amp + 6])
        finally:
            notifier.close()


class BotCommandsTests(unittest.TestCase):
    def setUp(self) -> None:
        import httpx
        import src.bot_commands as bot_mod

        self.httpx = httpx
        self.bot_mod = bot_mod

    def test_domain_aliases(self) -> None:
        from src import domain

        self.assertIs(self.bot_mod._parse_deadline_date, domain.parse_deadline_date)
        self.assertIs(self.bot_mod._is_active, domain.is_listing_active)

    def test_fetch_active_ilanlar_from_api_paginates_in_500_batches(self) -> None:
        page1 = [{"id": i, "il": "Ankara"} for i in range(500)]
        page2 = [{"id": i, "il": "Ankara"} for i in range(500, 620)]

        mock_client = MagicMock()
        mock_client.get.side_effect = [
            self.httpx.Response(200, json_data=page1),
            self.httpx.Response(200, json_data=page2),
        ]

        items = self.bot_mod._fetch_active_ilanlar_from_api(
            "http://api:8000", city_query="ankara", ilan_turu="memur", client=mock_client
        )
        self.assertEqual(len(items), 620)
        self.assertEqual(mock_client.get.call_count, 2)
        first_params = mock_client.get.call_args_list[0].kwargs["params"]
        second_params = mock_client.get.call_args_list[1].kwargs["params"]
        self.assertEqual(first_params["offset"], 0)
        self.assertEqual(first_params["limit"], 500)
        self.assertEqual(second_params["offset"], 500)

    def test_fetch_iller_from_api(self) -> None:
        mock_client = MagicMock()
        mock_client.get.return_value = self.httpx.Response(
            200,
            json_data=[{"il": "Adana", "ilan_sayisi": 4}, {"il": "Bursa", "ilan_sayisi": 2}],
        )
        counts = self.bot_mod._fetch_iller_from_api("http://api:8000/", client=mock_client)
        self.assertEqual(counts, [("Adana", 4), ("Bursa", 2)])
        called_url, = mock_client.get.call_args.args
        self.assertEqual(called_url, "http://api:8000/iller")
        self.assertEqual(mock_client.get.call_args.kwargs["params"], {"aktif_sadece": "true"})

    def test_get_active_ilanlar_non_alnum_city_returns_empty(self) -> None:
        with patch.dict(os.environ, {"API_BASE_URL": ""}):
            self.assertEqual(self.bot_mod._get_active_ilanlar(city_query="???"), [])

    def test_handle_message_group_ignores_plain_text_without_setting_cooldown(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "API_BASE_URL": ""}):
            listener = self.bot_mod.TelegramCommandListener(sync_replies=True)
        try:
            sent_messages = []
            listener._send_text = lambda cid, txt: sent_messages.append((cid, txt))

            # Plain text in group must be ignored and must NOT record cooldown
            listener._handle_message(999, "selam arkadaşlar", chat_type="group")
            listener._handle_message(999, "ankara", chat_type="supergroup")
            self.assertEqual(sent_messages, [])
            self.assertNotIn(999, listener._last_cmd_ts)

            # Immediately following slash command in the same group must succeed!
            listener._handle_message(999, "/start@iskur_bot", chat_type="group")
            self.assertEqual(len(sent_messages), 1)
            self.assertIn("Hoş Geldiniz", sent_messages[0][1])
            self.assertIn(999, listener._last_cmd_ts)
        finally:
            listener.stop()

    def test_handle_message_strips_botname_prunes_cooldown_and_shows_limit_note(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "API_BASE_URL": ""}):
            listener = self.bot_mod.TelegramCommandListener(sync_replies=True)
        try:
            # Seed >500 stale cooldown entries (>60s old)
            stale_ts = time.monotonic() - 120.0
            for cid in range(1000, 1510):
                listener._last_cmd_ts[cid] = stale_ts

            sent_messages = []
            listener._send_text = lambda cid, txt: sent_messages.append((cid, txt))
            fake_results = [_make_ilan(id=i, il="İstanbul", ilan_turu="memur") for i in range(25)]

            with patch.object(self.bot_mod, "_get_active_ilanlar", return_value=fake_results), patch.object(
                self.bot_mod.time, "sleep"
            ):
                listener._handle_message(42, "/memur@iskur_bot", chat_type="group")

            # Stale entries pruned
            self.assertLess(len(listener._last_cmd_ts), 10)
            self.assertIn(42, listener._last_cmd_ts)
            # Header + 20 formatted captions
            self.assertEqual(len(sent_messages), 21)
            self.assertIn("(ilk 20 gösteriliyor)", sent_messages[0][1])
            self.assertIn("🏛 <b>İŞKUR Kamu Memur Alım İlanı</b>", sent_messages[1][1])

            # Test /il@iskur_bot adana routing + limit note
            sent_messages.clear()
            listener._last_cmd_ts.clear()
            with patch.object(self.bot_mod, "_get_active_ilanlar", return_value=fake_results), patch.object(
                self.bot_mod.time, "sleep"
            ):
                listener._handle_message(43, "/il@iskur_bot istanbul", chat_type="supergroup")

            self.assertEqual(len(sent_messages), 21)
            self.assertIn("(ilk 20 gösteriliyor)", sent_messages[0][1])

            # Test /isci@iskur_bot limit note
            sent_messages.clear()
            listener._last_cmd_ts.clear()
            isci_results = [_make_ilan(id=i, il="Adana", ilan_turu="isci") for i in range(22)]
            with patch.object(self.bot_mod, "_get_active_ilanlar", return_value=isci_results), patch.object(
                self.bot_mod.time, "sleep"
            ):
                listener._handle_message(44, "/isci@iskur_bot", chat_type="private")

            self.assertEqual(len(sent_messages), 21)
            self.assertIn("(ilk 20 gösteriliyor)", sent_messages[0][1])
            self.assertIn("📢 <b>İŞKUR Kurumdışı İşçi İlanı</b>", sent_messages[1][1])
        finally:
            listener.stop()

    def test_handle_iller_uses_get_active_iller(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok"}):
            listener = self.bot_mod.TelegramCommandListener(sync_replies=True)
        try:
            sent_messages = []
            listener._send_text = lambda cid, txt: sent_messages.append((cid, txt))

            with patch.object(
                self.bot_mod, "_get_active_iller", return_value=[("Bursa", 3), ("Adana", 5)]
            ):
                listener._handle_message(77, "/iller@iskur_bot", chat_type="group")

            self.assertEqual(len(sent_messages), 1)
            body = sent_messages[0][1]
            self.assertIn("• Adana: 5 ilan", body)
            self.assertIn("• Bursa: 3 ilan", body)
        finally:
            listener.stop()

    def test_send_text_splits_over_4000_chars_and_retries_transient_errors(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok"}):
            listener = self.bot_mod.TelegramCommandListener(sync_replies=True)
        try:
            long_text = "\n".join(f"• İl_{i:03d}: {i} ilan" for i in range(300))
            self.assertGreater(len(long_text), 4000)

            mock_client = MagicMock()
            mock_client.post.side_effect = [
                self.httpx.Response(503, text="busy"),
                self.httpx.Response(200, json_data={"ok": True}),
                self.httpx.Response(200, json_data={"ok": True}),
            ]
            listener._client = mock_client

            with patch.object(self.bot_mod.time, "sleep"):
                listener._send_text(101, long_text)

            self.assertEqual(mock_client.post.call_count, 3)
            sent_chunks = [c.kwargs["json"]["text"] for c in mock_client.post.call_args_list[1:]]
            self.assertTrue(all(len(chunk) <= 4000 for chunk in sent_chunks))
            self.assertEqual("\n".join(sent_chunks), long_text)
        finally:
            listener.stop()

    def test_poll_once_and_poll_loop_exponential_backoff(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok"}):
            listener = self.bot_mod.TelegramCommandListener(sync_replies=True)
        try:
            mock_client = MagicMock()
            mock_client.get.side_effect = [
                self.httpx.Response(502, text="bad gateway"),
                self.httpx.Response(200, json_data={"ok": False, "description": "err"}),
                self.httpx.Response(
                    200,
                    json_data={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 50,
                                "message": {
                                    "chat": {"id": 12, "type": "private"},
                                    "text": "/start",
                                },
                            }
                        ],
                    },
                ),
            ]
            listener._client = mock_client
            handled = []
            listener._handle_message = lambda cid, txt, chat_type="private": handled.append(
                (cid, txt, chat_type)
            )

            wait_calls = []

            def _fake_wait(timeout):
                wait_calls.append(timeout)
                return False

            listener._stop_event = MagicMock()
            listener._stop_event.is_set.side_effect = [False, False, False, True]
            listener._stop_event.wait.side_effect = _fake_wait

            with self.assertLogs(self.bot_mod.logger, level="WARNING") as cm:
                listener._poll_loop()

            self.assertEqual(wait_calls, [3.0, 6.0])
            self.assertEqual(handled, [(12, "/start", "private")])
            self.assertEqual(listener._offset, 51)
            self.assertTrue(any("HTTP 502" in msg for msg in cm.output))
            self.assertTrue(any("ok=False" in msg for msg in cm.output))
        finally:
            listener._stop_event = MagicMock()
            listener.stop()

    def test_fetch_active_ilanlar_from_api_limit_bounds(self) -> None:
        mock_client = MagicMock()
        self.assertEqual(
            self.bot_mod._fetch_active_ilanlar_from_api(
                "http://api:8000", client=mock_client, limit=0
            ),
            [],
        )
        mock_client.get.assert_not_called()

        mock_client.get.return_value = self.httpx.Response(
            200, json_data=[{"id": i, "il": "Ankara"} for i in range(20)]
        )
        res20 = self.bot_mod._fetch_active_ilanlar_from_api(
            "http://api:8000", client=mock_client, limit=20
        )
        self.assertEqual(len(res20), 20)
        self.assertEqual(mock_client.get.call_count, 1)
        self.assertEqual(mock_client.get.call_args.kwargs["params"]["limit"], 20)

        mock_client.get.reset_mock()
        mock_client.get.side_effect = [
            self.httpx.Response(200, json_data=[{"id": i} for i in range(500)]),
            self.httpx.Response(200, json_data=[{"id": i} for i in range(500, 600)]),
        ]
        res600 = self.bot_mod._fetch_active_ilanlar_from_api(
            "http://api:8000", client=mock_client, limit=600
        )
        self.assertEqual(len(res600), 600)
        self.assertEqual(mock_client.get.call_args_list[0].kwargs["params"]["limit"], 500)
        self.assertEqual(mock_client.get.call_args_list[1].kwargs["params"]["limit"], 100)

    def test_handle_message_uses_limit_20_and_count_lookup(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "API_BASE_URL": ""}):
            listener = self.bot_mod.TelegramCommandListener(sync_replies=True)
        try:
            sent_messages = []
            listener._send_text = lambda cid, txt: sent_messages.append((cid, txt))

            # Exactly 20 items returned -> calls _get_active_ilan_count
            page20 = [_make_ilan(id=i, il="Ankara", ilan_turu="memur") for i in range(20)]
            with (
                patch.object(self.bot_mod, "_get_active_ilanlar", return_value=page20) as mock_get,
                patch.object(self.bot_mod, "_get_active_ilan_count", return_value=45) as mock_cnt,
                patch.object(self.bot_mod.time, "sleep"),
            ):
                listener._handle_message(501, "/memur")

            mock_get.assert_called_once_with(ilan_turu="memur", limit=20)
            mock_cnt.assert_called_once_with(ilan_turu="memur")
            self.assertIn("<b>45</b> kamu memur alım ilanı bulundu (ilk 20 gösteriliyor):", sent_messages[0][1])

            # Fewer than 20 items -> does NOT call _get_active_ilan_count
            sent_messages.clear()
            listener._last_cmd_ts.clear()
            page5 = [_make_ilan(id=i, il="İzmir", ilan_turu="isci") for i in range(5)]
            with (
                patch.object(self.bot_mod, "_get_active_ilanlar", return_value=page5) as mock_get2,
                patch.object(self.bot_mod, "_get_active_ilan_count") as mock_cnt2,
                patch.object(self.bot_mod.time, "sleep"),
            ):
                listener._handle_message(502, "/il izmir")

            mock_get2.assert_called_once_with(city_query="izmir", limit=20)
            mock_cnt2.assert_not_called()
            self.assertNotIn("ilk 20 gösteriliyor", sent_messages[0][1])
        finally:
            listener.stop()

    def test_split_text_respects_utf16_length_and_stop_joins_thread(self) -> None:
        chunks = self.bot_mod._split_text("😀" * 10, max_len=6)
        self.assertEqual("".join(chunks), "😀" * 10)
        self.assertTrue(all(self.bot_mod._utf16_len(c) <= 6 for c in chunks))

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok"}):
            listener = self.bot_mod.TelegramCommandListener(sync_replies=True)
        fake_thread = MagicMock(spec=threading.Thread)
        fake_thread.is_alive.return_value = True
        listener._thread = fake_thread
        listener.stop()
        fake_thread.join.assert_called_once_with(timeout=5.0)

    def test_bot_commands_redacts_telegram_token_in_error_logs(self) -> None:
        secret = "555666:SECRET_CMD_TOKEN"
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": secret, "API_BASE_URL": ""}):
            listener = self.bot_mod.TelegramCommandListener(sync_replies=True)
        try:
            mock_client = MagicMock()
            mock_client.post.side_effect = self.httpx.RequestError(
                f"Failed https://api.telegram.org/bot{secret}/sendMessage"
            )
            mock_client.get.return_value = self.httpx.Response(
                500, text=f"https://api.telegram.org/bot{secret}/getUpdates"
            )
            listener._client = mock_client

            with (
                patch.object(self.bot_mod.time, "sleep"),
                self.assertLogs(self.bot_mod.logger, level="WARNING") as cm,
            ):
                listener._send_text(1, "merhaba")
                listener._poll_once()

            joined = "\n".join(cm.output)
            self.assertNotIn(secret, joined)
            self.assertIn("/bot<REDACTED>/sendMessage", joined)
            self.assertIn("/bot<REDACTED>/getUpdates", joined)
        finally:
            listener.stop()


if __name__ == "__main__":
    unittest.main()

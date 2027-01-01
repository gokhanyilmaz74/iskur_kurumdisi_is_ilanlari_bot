import html
import logging
import os
import time
from pathlib import Path

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.database import Ilan
from src.text_utils import clean_kurum_adi, tr_title_case, tr_upper

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"


class TelegramNotifier:
    """Sends announcement notifications and PDF attachments via Telegram Bot API."""

    def __init__(self) -> None:
        self.bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.timeout = httpx.Timeout(60.0, connect=15.0)

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def _format_caption(self, ilan: Ilan) -> str:
        ilan_turu = getattr(ilan, "ilan_turu", "isci") or "isci"
        il = html.escape(ilan.il or "-")
        ilce = html.escape(ilan.ilce) if ilan.ilce else None
        kurum_raw = clean_kurum_adi(ilan.kurum_adi or ilan.baslik)
        kurum = html.escape(kurum_raw)
        url = html.escape(ilan.pdf_url)

        raw_meslek = ilan.meslek_adi or ""
        if raw_meslek:
            letters = [c for c in raw_meslek if c.isalpha()]
            if letters and sum(1 for c in letters if c == tr_upper(c)) / len(letters) > 0.85:
                raw_meslek = tr_title_case(raw_meslek) or raw_meslek
        kadro = html.escape(raw_meslek or "Belirtilmemiş")

        alim_sayisi = html.escape(ilan.acik_is_sayisi or "Belirtilmemiş")
        basvuru_tarih = html.escape(
            ilan.basvuru_tarihleri or ilan.son_basvuru_tarihi or "Belirtilmemiş"
        )
        kpss = html.escape(ilan.kpss_bilgisi) if getattr(ilan, "kpss_bilgisi", None) else None

        if ilan_turu == "memur":
            header = "🏛 <b>İŞKUR Kamu Memur Alım İlanı</b>"
        else:
            header = "📢 <b>İŞKUR Kurumdışı Kamu İşçi İlanı</b>"

        lines = [
            header,
            f"📍 <b>İl:</b> {il}" + (f" / {ilce}" if ilce else ""),
            f"🏢 <b>Kurum:</b> {kurum}",
        ]
        if raw_meslek.startswith("•"):
            lines.append(f"📌 <b>Kadro / Pozisyon:</b>\n{kadro}")
        else:
            lines.append(f"📌 <b>Kadro / Pozisyon:</b> {kadro}")

        lines.append(f"👥 <b>Alım Sayısı:</b> {alim_sayisi}")
        if ilan_turu == "memur" and kpss:
            lines.append(f"🎓 <b>KPSS:</b> {kpss}")
        lines.append(f"📅 <b>Başvuru Tarihleri:</b> {basvuru_tarih}")
        lines.append(f'🔗 <b>İlan Bağlantısı:</b> <a href="{url}">İlan Bağlantısı</a>')

        return "\n".join(lines)[:4000]

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=6),
        retry=retry_if_exception_type(httpx.RequestError),
        reraise=True,
    )
    def _post_message(self, payload: dict) -> httpx.Response:
        endpoint = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendMessage"
        with httpx.Client(timeout=self.timeout) as client:
            return client.post(endpoint, json=payload)

    def send_ilan(self, ilan: Ilan) -> bool:
        """
        Send an announcement text message via Telegram Bot API (no PDF attachment).
        Returns True on success, False otherwise.
        """
        if not self.is_configured():
            logger.warning(
                "TELEGRAM_BOT_TOKEN veya TELEGRAM_CHAT_ID tanımlı değil; bildirim atlandı (ilan id=%s).",
                ilan.id,
            )
            return False

        message_text = self._format_caption(ilan)

        try:
            payload = {
                "chat_id": self.chat_id,
                "text": message_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            resp = self._post_message(payload)

            if resp.status_code == 200 and resp.json().get("ok"):
                logger.info("Telegram bildirimi gönderildi: id=%s il=%s", ilan.id, ilan.il)
                time.sleep(1.5)  # Respect Telegram rate limits
                return True

            logger.error(
                "Telegram API hatası (id=%s): HTTP %s — %s",
                ilan.id,
                resp.status_code,
                resp.text[:300],
            )
            return False

        except Exception as exc:
            logger.exception("Telegram gönderimi sırasında hata (id=%s): %s", ilan.id, exc)
            return False

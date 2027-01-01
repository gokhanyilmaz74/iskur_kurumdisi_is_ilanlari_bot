import html
import logging
import os
import time
from typing import Optional

import httpx

from src.database import Ilan
from src.text_utils import clean_kurum_adi, tr_title_case, tr_upper

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
_TRANSIENT_STATUS_CODES = (500, 502, 503, 504)
_MAX_MESSAGE_CHARS = 4000


class _TransientTelegramError(Exception):
    """Raised on retryable Telegram Bot API responses (429 / 5xx)."""

    def __init__(self, message: str, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _extract_retry_after(resp: httpx.Response) -> Optional[float]:
    raw = None
    try:
        data = resp.json()
        if isinstance(data, dict):
            params = data.get("parameters")
            if isinstance(params, dict):
                raw = params.get("retry_after")
    except Exception:
        pass
    if raw is None and getattr(resp, "headers", None):
        raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        val = float(raw)
        return min(max(val, 0.0), 30.0)
    except (TypeError, ValueError):
        return None


def _fit_html_escaped(raw_text: str, budget: int) -> str:
    """
    Truncate raw unescaped text before calling html.escape() so that the
    escaped output fits within `budget` characters without ever splitting
    HTML entities or tags.
    """
    if budget <= 0:
        return ""
    escaped = html.escape(raw_text)
    if len(escaped) <= budget:
        return escaped

    if budget <= 3:
        lo, hi = 0, len(raw_text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(html.escape(raw_text[:mid])) <= budget:
                lo = mid
            else:
                hi = mid - 1
        return html.escape(raw_text[:lo])

    lo, hi = 0, len(raw_text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = raw_text[:mid].rstrip() + "..."
        if len(html.escape(candidate)) <= budget:
            lo = mid
        else:
            hi = mid - 1

    if lo == 0:
        return "..." if len("...") <= budget else ""

    result = html.escape(raw_text[:lo].rstrip() + "...")
    while len(result) > budget and lo > 0:
        lo -= 1
        result = html.escape(raw_text[:lo].rstrip() + "...") if lo > 0 else "..."
    return result if len(result) <= budget else ""


class TelegramNotifier:
    """Sends announcement notifications via Telegram Bot API."""

    def __init__(self) -> None:
        self.bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.timeout = httpx.Timeout(60.0, connect=15.0)
        self._client = httpx.Client(timeout=self.timeout)

    def close(self) -> None:
        if getattr(self, "_client", None) is not None:
            self._client.close()

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def format_ilan_caption(self, ilan: Ilan) -> str:
        ilan_turu = getattr(ilan, "ilan_turu", "isci") or "isci"
        il = html.escape(getattr(ilan, "il", None) or "-")
        ilce_raw = getattr(ilan, "ilce", None)
        ilce = html.escape(ilce_raw) if ilce_raw else None
        kurum_raw = clean_kurum_adi(getattr(ilan, "kurum_adi", None) or getattr(ilan, "baslik", None))
        url = html.escape(getattr(ilan, "pdf_url", None) or "")

        raw_meslek = getattr(ilan, "meslek_adi", None) or ""
        if raw_meslek:
            letters = [c for c in raw_meslek if c.isalpha()]
            if letters and sum(1 for c in letters if c == tr_upper(c)) / len(letters) > 0.85:
                raw_meslek = tr_title_case(raw_meslek) or raw_meslek
        kadro_raw = raw_meslek or "Belirtilmemiş"

        alim_sayisi = html.escape(getattr(ilan, "acik_is_sayisi", None) or "Belirtilmemiş")
        basvuru_tarih = html.escape(
            getattr(ilan, "basvuru_tarihleri", None)
            or getattr(ilan, "son_basvuru_tarihi", None)
            or "Belirtilmemiş"
        )
        kpss_raw = getattr(ilan, "kpss_bilgisi", None)
        kpss = html.escape(kpss_raw) if kpss_raw else None

        if ilan_turu == "memur":
            header = "🏛 <b>İŞKUR Kamu Memur Alım İlanı</b>"
        else:
            header = "📢 <b>İŞKUR Kurumdışı Kamu İşçi İlanı</b>"

        il_line = f"📍 <b>İl:</b> {il}" + (f" / {ilce}" if ilce else "")
        kurum_prefix = "🏢 <b>Kurum:</b> "
        kadro_prefix = (
            "📌 <b>Kadro / Pozisyon:</b>\n"
            if raw_meslek.startswith("•")
            else "📌 <b>Kadro / Pozisyon:</b> "
        )

        footer_lines = [f"👥 <b>Alım Sayısı:</b> {alim_sayisi}"]
        if ilan_turu == "memur" and kpss:
            footer_lines.append(f"🎓 <b>KPSS:</b> {kpss}")
        footer_lines.append(f"📅 <b>Başvuru Tarihleri:</b> {basvuru_tarih}")
        footer_lines.append(f'🔗 <b>İlan Bağlantısı:</b> <a href="{url}">İlan Bağlantısı</a>')

        fixed_text = "\n".join([header, il_line, kurum_prefix, kadro_prefix] + footer_lines)
        budget = max(0, _MAX_MESSAGE_CHARS - len(fixed_text))

        kurum = html.escape(kurum_raw)
        kadro = html.escape(kadro_raw)

        if len(kurum) + len(kadro) > budget:
            if len(kurum) > budget // 2 and len(kadro) > budget // 2:
                kurum_budget = budget // 2
                kurum = _fit_html_escaped(kurum_raw, kurum_budget)
                kadro = _fit_html_escaped(kadro_raw, max(0, budget - len(kurum)))
            elif len(kurum) > budget - min(len(kadro), 200):
                kadro_target = min(len(kadro), max(budget // 2, 100) if budget >= 200 else budget // 2)
                kurum_budget = max(0, budget - kadro_target)
                kurum = _fit_html_escaped(kurum_raw, kurum_budget)
                kadro = _fit_html_escaped(kadro_raw, max(0, budget - len(kurum)))
            else:
                kadro = _fit_html_escaped(kadro_raw, max(0, budget - len(kurum)))

        lines = [
            header,
            il_line,
            f"{kurum_prefix}{kurum}",
            f"{kadro_prefix}{kadro}",
            *footer_lines,
        ]
        return "\n".join(lines)

    def _format_caption(self, ilan: Ilan) -> str:
        return self.format_ilan_caption(ilan)

    def _post_message(self, payload: dict) -> httpx.Response:
        endpoint = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendMessage"
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self._client.post(endpoint, json=payload)
                if resp.status_code == 429:
                    retry_after = _extract_retry_after(resp)
                    raise _TransientTelegramError(
                        "Telegram API rate limit (HTTP 429)",
                        retry_after=retry_after,
                    )
                if resp.status_code in _TRANSIENT_STATUS_CODES:
                    raise _TransientTelegramError(
                        f"Telegram API geçici HTTP {resp.status_code} hatası"
                    )
                return resp
            except (httpx.RequestError, _TransientTelegramError) as exc:
                if attempt >= max_attempts:
                    raise
                if isinstance(exc, _TransientTelegramError) and exc.retry_after is not None:
                    delay = min(max(exc.retry_after, 0.0), 30.0)
                else:
                    delay = min(float(2 ** (attempt - 1)), 6.0)
                logger.warning(
                    "Telegram gönderimi yeniden denenecek (deneme %d/%d, %.1f sn): %s",
                    attempt,
                    max_attempts,
                    delay,
                    exc,
                )
                time.sleep(delay)
        raise RuntimeError("Telegram gönderim döngüsü beklenmedik şekilde sonlandı")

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

        message_text = self.format_ilan_caption(ilan)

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

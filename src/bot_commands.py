import html
import logging
import os
import re
import threading
import time
from collections import Counter
from datetime import date, datetime
from types import SimpleNamespace
from typing import List, Optional

import httpx
from sqlalchemy import select
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src.database import Ilan, get_session
from src.notifier import TELEGRAM_API_BASE, TelegramNotifier
from src.scraper import slugify_tr

logger = logging.getLogger(__name__)


def _fetch_active_ilanlar_from_api(
    api_base_url: str,
    city_query: Optional[str] = None,
    ilan_turu: Optional[str] = None,
) -> List[SimpleNamespace]:
    """Fetch active announcements from the FastAPI server."""
    url = f"{api_base_url.rstrip('/')}/ilanlar"
    params = {"aktif_sadece": "true", "limit": 500}
    if city_query:
        params["il"] = city_query
    if ilan_turu:
        params["ilan_turu"] = ilan_turu
    with httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0)) as client:
        resp = client.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
    return [SimpleNamespace(**item) for item in data]


def _parse_deadline_date(raw: Optional[str]) -> Optional[date]:
    """Extract the last DD.MM.YYYY / DD/MM/YYYY date from a deadline string."""
    if not raw:
        return None
    matches = re.findall(r"\b(\d{2})[./-](\d{2})[./-](\d{4})\b", raw)
    if not matches:
        return None
    day, month, year = matches[-1]
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def _is_active(ilan: Ilan, today: date) -> bool:
    """Return True if the listing's deadline has not yet passed."""
    deadline = _parse_deadline_date(ilan.son_basvuru_tarihi)
    if deadline is None:
        deadline = _parse_deadline_date(ilan.basvuru_tarihleri)
    if deadline is None:
        # If no parseable date exists, keep it visible rather than hiding it silently
        return True
    return deadline >= today


def _get_active_ilanlar(
    city_query: Optional[str] = None,
    ilan_turu: Optional[str] = None,
) -> List:
    api_base_url = os.getenv("API_BASE_URL", "").strip()
    if api_base_url:
        try:
            return _fetch_active_ilanlar_from_api(
                api_base_url, city_query=city_query, ilan_turu=ilan_turu
            )
        except Exception as exc:
            logger.warning("API üzerinden ilanlar çekilemedi (%s): %s — DB'ye düşülüyor.", api_base_url, exc)

    today = date.today()
    target_slug = slugify_tr(city_query, max_len=40) if city_query else None

    with get_session() as session:
        rows = list(session.execute(select(Ilan).order_by(Ilan.id.desc())).scalars().all())

    active = [r for r in rows if _is_active(r, today)]
    if ilan_turu:
        turu = ilan_turu.strip().lower()
        active = [r for r in active if (r.ilan_turu or "isci") == turu]
    if target_slug:
        active = [r for r in active if slugify_tr(r.il, max_len=40) == target_slug]
    return active


class TelegramCommandListener:
    """Background long-polling listener for /start, /iller, and /il <sehir> commands."""

    def __init__(self) -> None:
        self.bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.notifier = TelegramNotifier()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._offset: int = 0
        self._last_cmd_ts: dict[int, float] = {}
        self._cooldown_sec: float = 2.0

    def is_configured(self) -> bool:
        return bool(self.bot_token)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=6),
        retry=retry_if_exception_type(httpx.RequestError),
        reraise=True,
    )
    def _post_text(self, payload: dict) -> httpx.Response:
        endpoint = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendMessage"
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            return client.post(endpoint, json=payload)

    def _send_text(self, chat_id: int, text: str) -> None:
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            self._post_text(payload)
        except Exception as exc:
            logger.warning("Komut yanıtı gönderilemedi (chat_id=%s): %s", chat_id, exc)

    def _handle_message(self, chat_id: int, text: str) -> None:
        cmd = text.strip()
        if not cmd:
            return

        now = time.monotonic()
        last = self._last_cmd_ts.get(chat_id, 0.0)
        if now - last < self._cooldown_sec:
            return
        self._last_cmd_ts[chat_id] = now

        lower = cmd.lower()
        if lower.startswith("/start") or lower.startswith("/help") or lower.startswith("/yardim"):
            welcome = (
                "👋 <b>İŞKUR Kamu Memur &amp; Kurumdışı İşçi İlanları Botuna Hoş Geldiniz!</b>\n\n"
                "Kullanabileceğiniz komutlar:\n"
                "• <code>/iller</code> — Günü geçmemiş ilanı olan illeri listeler\n"
                "• <code>/il adana</code> — Seçtiğiniz ildeki aktif ilanları getirir\n"
                "• <code>/memur</code> — Güncel kamu memur alım ilanlarını listeler\n"
                "• <code>/isci</code> — Güncel kurumdışı kamu işçi ilanlarını listeler\n"
                "• <code>/ilanlar</code> — Her iki ilan türünü birlikte listeler\n"
                "• Doğrudan il adını da yazabilirsiniz (ör. <code>bartın</code>)"
            )
            self._send_text(chat_id, welcome)
            return

        if lower.startswith("/memur"):
            results = _get_active_ilanlar(ilan_turu="memur")
            self._send_listing_results(
                chat_id,
                "Şu anda günü geçmemiş kamu memur alım ilanı bulunmuyor.",
                f"🏛️ Güncel <b>{len(results)}</b> kamu memur alım ilanı bulundu:",
                results,
            )
            return

        if lower.startswith("/isci"):
            results = _get_active_ilanlar(ilan_turu="isci")
            self._send_listing_results(
                chat_id,
                "Şu anda günü geçmemiş kamu işçi alım ilanı bulunmuyor.",
                f"📢 Güncel <b>{len(results)}</b> kamu işçi alım ilanı bulundu:",
                results,
            )
            return

        if lower.startswith("/ilanlar"):
            results = _get_active_ilanlar()
            self._send_listing_results(
                chat_id,
                "Şu anda günü geçmemiş aktif ilan bulunmuyor.",
                f"📋 Toplam <b>{len(results)}</b> güncel ilan bulundu (ilk 20 gösteriliyor):",
                results,
            )
            return

        if lower.startswith("/iller"):
            active = _get_active_ilanlar()
            if not active:
                self._send_text(chat_id, "Şu anda günü geçmemiş aktif ilan bulunmuyor.")
                return
            counts = Counter(r.il for r in active)
            lines = ["📍 <b>Aktif İlanı Olan İller</b>"]
            for il_name, cnt in sorted(counts.items(), key=lambda x: x[0]):
                lines.append(f"• {html.escape(il_name)}: {cnt} ilan")
            lines.append("\nDetay için: <code>/il il_adi</code>")
            self._send_text(chat_id, "\n".join(lines))
            return

        if lower.startswith("/il "):
            city = cmd[4:].strip()
        elif lower == "/il":
            self._send_text(chat_id, "Lütfen bir il adı yazın. Örnek: <code>/il adana</code>")
            return
        elif cmd.startswith("/"):
            self._send_text(
                chat_id,
                "Bilinmeyen komut. Kullanım:\n• <code>/iller</code>\n• <code>/il adana</code>",
            )
            return
        else:
            city = cmd

        results = _get_active_ilanlar(city_query=city)
        if not results:
            self._send_text(
                chat_id,
                f"🔍 <b>{html.escape(city)}</b> için günü geçmemiş aktif ilan bulunamadı.\n"
                "Aktif illeri görmek için: <code>/iller</code>",
            )
            return

        self._send_text(
            chat_id,
            f"📌 <b>{html.escape(results[0].il)}</b> için günü geçmemiş <b>{len(results)}</b> ilan bulundu:",
        )
        for ilan in results[:20]:
            msg = self.notifier._format_caption(ilan)
            self._send_text(chat_id, msg)
            time.sleep(0.7)

    def _send_listing_results(self, chat_id: int, empty_msg: str, header: str, results: List) -> None:
        if not results:
            self._send_text(chat_id, empty_msg)
            return
        self._send_text(chat_id, header)
        for ilan in results[:20]:
            self._send_text(chat_id, self.notifier._format_caption(ilan))
            time.sleep(0.7)

    def _poll_loop(self) -> None:
        logger.info("Telegram komut dinleyicisi (getUpdates) başlatıldı.")
        endpoint = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/getUpdates"
        while not self._stop_event.is_set():
            try:
                params = {"timeout": 25, "offset": self._offset}
                with httpx.Client(timeout=httpx.Timeout(35.0, connect=10.0)) as client:
                    resp = client.get(endpoint, params=params)
                if resp.status_code != 200:
                    time.sleep(3)
                    continue
                data = resp.json()
                if not data.get("ok"):
                    time.sleep(3)
                    continue

                for update in data.get("result", []):
                    self._offset = update["update_id"] + 1
                    message = update.get("message") or update.get("edited_message")
                    if not message:
                        continue
                    chat = message.get("chat") or {}
                    chat_id = chat.get("id")
                    text = message.get("text") or ""
                    if chat_id and text:
                        self._handle_message(chat_id, text)
            except Exception as exc:
                logger.debug("getUpdates polling hatası: %s", exc)
                time.sleep(5)

    def start(self) -> None:
        if not self.is_configured():
            logger.warning("TELEGRAM_BOT_TOKEN tanımlı değil; komut dinleyicisi başlatılmadı.")
            return
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="telegram_cmds")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

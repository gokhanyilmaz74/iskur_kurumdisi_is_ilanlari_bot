import html
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import List, Optional, Tuple

import httpx
from sqlalchemy import func, or_, select

from src.database import Ilan, get_session
from src.domain import (
    is_listing_active,
    parse_deadline_date,
    slugify_city,
    slugify_tr,
    today_tr,
)
from src.notifier import TELEGRAM_API_BASE, TelegramNotifier, _extract_retry_after, _utf16_len
from src.text_utils import redact_telegram_token

logger = logging.getLogger(__name__)

_parse_deadline_date = parse_deadline_date
_is_active = is_listing_active

_TRANSIENT_STATUS_CODES = (500, 502, 503, 504)
_MAX_TELEGRAM_TEXT_CHARS = 4000


class _TransientBotApiError(Exception):
    """Raised on retryable Telegram Bot API responses (429 / 5xx)."""

    def __init__(self, message: str, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _split_text(text: str, max_len: int = _MAX_TELEGRAM_TEXT_CHARS) -> List[str]:
    """Split a long Telegram message into <= max_len UTF-16 code-unit chunks on newline boundaries."""
    if _utf16_len(text) <= max_len:
        return [text]

    chunks: List[str] = []
    current_lines: List[str] = []
    current_len = 0

    for line in text.split("\n"):
        line_len = _utf16_len(line)
        if line_len > max_len:
            if current_lines:
                chunks.append("\n".join(current_lines))
                current_lines = []
                current_len = 0
            pos = 0
            n = len(line)
            while pos < n:
                lo, hi = pos + 1, n
                best = pos + 1
                while lo <= hi:
                    mid = (lo + hi) // 2
                    if _utf16_len(line[pos:mid]) <= max_len:
                        best = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1
                if best <= pos:
                    best = pos + 1
                chunks.append(line[pos:best])
                pos = best
            continue

        added_len = line_len if not current_lines else line_len + 1
        if current_len + added_len > max_len:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_len = line_len
        else:
            current_lines.append(line)
            current_len += added_len

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


def _fetch_active_ilanlar_from_api(
    api_base_url: str,
    city_query: Optional[str] = None,
    ilan_turu: Optional[str] = None,
    client: Optional[httpx.Client] = None,
    *,
    limit: Optional[int] = None,
    max_pages: int = 20,
) -> List[SimpleNamespace]:
    """Fetch active announcements from the FastAPI server with bounded pagination."""
    if limit is not None and limit < 1:
        return []
    url = f"{api_base_url.rstrip('/')}/ilanlar"
    results: List[SimpleNamespace] = []
    offset = 0
    pages = 0
    owns_client = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0))

    try:
        while pages < max_pages:
            if limit is not None:
                remaining = limit - len(results)
                if remaining < 1:
                    break
                page_size = min(remaining, 500)
            else:
                page_size = 500

            params: dict = {
                "aktif_sadece": "true",
                "limit": page_size,
                "offset": offset,
            }
            if city_query:
                params["il"] = city_query
            if ilan_turu:
                params["ilan_turu"] = ilan_turu
            resp = http.get(url, params=params)
            resp.raise_for_status()
            batch = resp.json()
            pages += 1
            if not batch:
                break
            results.extend(SimpleNamespace(**item) for item in batch)
            if len(batch) < page_size:
                break
            offset += page_size
    finally:
        if owns_client:
            http.close()

    return results[:limit] if limit is not None else results


def _fetch_iller_from_api(
    api_base_url: str,
    ilan_turu: Optional[str] = None,
    client: Optional[httpx.Client] = None,
) -> List[Tuple[str, int]]:
    """Fetch active province summary counts from FastAPI GET /iller?aktif_sadece=true."""
    url = f"{api_base_url.rstrip('/')}/iller"
    params: dict = {"aktif_sadece": "true"}
    if ilan_turu:
        params["ilan_turu"] = ilan_turu
    owns_client = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0))

    try:
        resp = http.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
        return [
            (str(item["il"]), int(item["ilan_sayisi"]))
            for item in data
            if isinstance(item, dict) and "il" in item and "ilan_sayisi" in item
        ]
    finally:
        if owns_client:
            http.close()


def _get_active_ilanlar(
    city_query: Optional[str] = None,
    ilan_turu: Optional[str] = None,
    limit: Optional[int] = None,
) -> List:
    if limit is not None and limit < 1:
        return []
    api_base_url = os.getenv("API_BASE_URL", "").strip()
    if api_base_url:
        try:
            return _fetch_active_ilanlar_from_api(
                api_base_url,
                city_query=city_query,
                ilan_turu=ilan_turu,
                limit=limit,
            )
        except Exception as exc:
            logger.warning(
                "API üzerinden ilanlar çekilemedi (%s): %s — DB'ye düşülüyor.",
                redact_telegram_token(api_base_url),
                redact_telegram_token(str(exc)),
            )

    target_slug: Optional[str] = None
    if city_query:
        target_slug = slugify_city(city_query, max_len=40)
        if target_slug is None:
            return []

    today = today_tr()
    stmt = select(Ilan).where(
        or_(Ilan.son_basvuru_date.is_(None), Ilan.son_basvuru_date >= today)
    )
    if ilan_turu:
        stmt = stmt.where(Ilan.ilan_turu == ilan_turu.strip().lower())
    if target_slug is not None:
        stmt = stmt.where(Ilan.il_slug == target_slug)
    stmt = stmt.order_by(Ilan.id.desc())
    if limit is not None:
        stmt = stmt.limit(limit)

    with get_session() as session:
        rows = list(session.execute(stmt).scalars().all())

    return [r for r in rows if is_listing_active(r, today)]


def _get_active_ilan_count(
    city_query: Optional[str] = None,
    ilan_turu: Optional[str] = None,
) -> Optional[int]:
    """Return total active announcement count via lightweight API summary or DB COUNT."""
    norm_turu = ilan_turu.strip().lower() if ilan_turu else None
    api_base_url = os.getenv("API_BASE_URL", "").strip()
    if api_base_url:
        try:
            if city_query:
                target_slug = slugify_city(city_query, max_len=40)
                if target_slug is None:
                    return 0
                iller = _fetch_iller_from_api(api_base_url, ilan_turu=norm_turu)
                return sum(
                    cnt
                    for il_name, cnt in iller
                    if slugify_city(il_name, max_len=40) == target_slug
                )
            url = f"{api_base_url.rstrip('/')}/istatistikler"
            with httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0)) as http:
                resp = http.get(url)
                resp.raise_for_status()
                data = resp.json()
            if isinstance(data, dict):
                if norm_turu in ("isci", "memur"):
                    section = data.get(norm_turu)
                    if isinstance(section, dict) and "aktif" in section:
                        return int(section["aktif"])
                if "aktif_toplam" in data:
                    return int(data["aktif_toplam"])
        except Exception as exc:
            logger.warning(
                "API üzerinden ilan sayısı çekilemedi (%s): %s — DB'ye düşülüyor.",
                redact_telegram_token(api_base_url),
                redact_telegram_token(str(exc)),
            )

    target_slug: Optional[str] = None
    if city_query:
        target_slug = slugify_city(city_query, max_len=40)
        if target_slug is None:
            return 0

    today = today_tr()
    stmt = select(func.count(Ilan.id)).where(
        or_(Ilan.son_basvuru_date.is_(None), Ilan.son_basvuru_date >= today)
    )
    if norm_turu:
        stmt = stmt.where(Ilan.ilan_turu == norm_turu)
    if target_slug is not None:
        stmt = stmt.where(Ilan.il_slug == target_slug)

    try:
        with get_session() as session:
            row = session.execute(stmt).first()
        if row is None:
            return None
        return int(row[0])
    except Exception as exc:
        logger.warning(
            "DB üzerinden aktif ilan sayısı alınamadı: %s",
            redact_telegram_token(str(exc)),
        )
        return None


def _get_active_iller(ilan_turu: Optional[str] = None) -> List[Tuple[str, int]]:
    api_base_url = os.getenv("API_BASE_URL", "").strip()
    if api_base_url:
        try:
            return _fetch_iller_from_api(api_base_url, ilan_turu=ilan_turu)
        except Exception as exc:
            logger.warning(
                "API üzerinden iller çekilemedi (%s): %s — DB'ye düşülüyor.",
                redact_telegram_token(api_base_url),
                redact_telegram_token(str(exc)),
            )

    today = today_tr()
    stmt = (
        select(Ilan.il, func.count(Ilan.id))
        .where(or_(Ilan.son_basvuru_date.is_(None), Ilan.son_basvuru_date >= today))
        .group_by(Ilan.il)
        .order_by(Ilan.il.asc())
    )
    if ilan_turu:
        stmt = stmt.where(Ilan.ilan_turu == ilan_turu.strip().lower())

    with get_session() as session:
        rows = session.execute(stmt).all()

    return [(str(il_name), int(cnt)) for il_name, cnt in rows]


def _normalize_command(cmd: str) -> Tuple[str, str]:
    """
    Parse an incoming message into (normalized_command, rest_args).
    Strips optional @bot_username suffix from slash commands.
    """
    if not cmd.startswith("/"):
        return "", cmd
    parts = cmd.split(None, 1)
    token = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    if "@" in token:
        token = token.split("@", 1)[0]
    return token.lower(), rest


class TelegramCommandListener:
    """Background long-polling listener for /start, /iller, /il, /memur, /isci, /ilanlar commands."""

    def __init__(self, *, sync_replies: bool = False) -> None:
        self.bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.notifier = TelegramNotifier()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._offset: int = 0
        self._last_cmd_ts: dict[int, float] = {}
        self._cooldown_sec: float = 2.0
        self._sync_replies = sync_replies
        self._client = httpx.Client(timeout=httpx.Timeout(35.0, connect=10.0))
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tg_reply")

    def is_configured(self) -> bool:
        return bool(self.bot_token)

    def _post_text(self, payload: dict) -> httpx.Response:
        endpoint = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/sendMessage"
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self._client.post(endpoint, json=payload)
                if resp.status_code == 429:
                    retry_after = _extract_retry_after(resp)
                    raise _TransientBotApiError(
                        "Telegram sendMessage rate limit (HTTP 429)",
                        retry_after=retry_after,
                    )
                if resp.status_code in _TRANSIENT_STATUS_CODES:
                    raise _TransientBotApiError(
                        f"Telegram sendMessage geçici HTTP {resp.status_code} hatası"
                    )
                return resp
            except (httpx.RequestError, _TransientBotApiError) as exc:
                if attempt >= max_attempts:
                    raise
                if isinstance(exc, _TransientBotApiError) and exc.retry_after is not None:
                    delay = min(max(exc.retry_after, 0.0), 30.0)
                else:
                    delay = min(float(2 ** (attempt - 1)), 6.0)
                logger.warning(
                    "Komut yanıtı yeniden denenecek (deneme %d/%d, %.1f sn): %s",
                    attempt,
                    max_attempts,
                    delay,
                    redact_telegram_token(str(exc)),
                )
                time.sleep(delay)
        raise RuntimeError("Telegram komut yanıtı döngüsü beklenmedik şekilde sonlandı")

    def _send_text(self, chat_id: int, text: str) -> None:
        for chunk in _split_text(text, max_len=_MAX_TELEGRAM_TEXT_CHARS):
            payload = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            try:
                resp = self._post_text(payload)
                ok = False
                try:
                    ok = resp.status_code == 200 and bool(resp.json().get("ok"))
                except Exception:
                    ok = False
                if not ok:
                    logger.warning(
                        "Komut yanıtı Telegram API hatası (chat_id=%s): HTTP %s — %s",
                        chat_id,
                        resp.status_code,
                        redact_telegram_token(resp.text[:300]),
                    )
            except Exception as exc:
                logger.warning(
                    "Komut yanıtı gönderilemedi (chat_id=%s): %s",
                    chat_id,
                    redact_telegram_token(str(exc)),
                )

    def _dispatch_listing_results(
        self, chat_id: int, empty_msg: str, header: str, results: List
    ) -> None:
        if not results:
            self._send_text(chat_id, empty_msg)
            return
        if self._sync_replies:
            self._send_listing_results(chat_id, empty_msg, header, results)
            return
        try:
            self._executor.submit(
                self._send_listing_results, chat_id, empty_msg, header, results
            )
        except RuntimeError:
            # Executor already shut down
            logger.debug("Yanıt gönderimi atlandı; dinleyici durduruluyor (chat_id=%s).", chat_id)

    def _send_listing_results(
        self, chat_id: int, empty_msg: str, header: str, results: List
    ) -> None:
        if not results:
            self._send_text(chat_id, empty_msg)
            return
        self._send_text(chat_id, header)
        for ilan in results[:20]:
            if self._stop_event.is_set():
                break
            self._send_text(chat_id, self.notifier.format_ilan_caption(ilan))
            time.sleep(0.7)

    def _handle_message(self, chat_id: int, text: str, chat_type: str = "private") -> None:
        cmd = text.strip()
        if not cmd:
            return

        # Ignore plain non-slash messages in group/supergroup chats BEFORE cooldown check
        if chat_type in ("group", "supergroup") and not cmd.startswith("/"):
            return

        now = time.monotonic()
        last = self._last_cmd_ts.get(chat_id, 0.0)
        if now - last < self._cooldown_sec:
            return

        if len(self._last_cmd_ts) > 500:
            cutoff = now - 60.0
            self._last_cmd_ts = {
                cid: ts for cid, ts in self._last_cmd_ts.items() if ts >= cutoff
            }
        self._last_cmd_ts[chat_id] = now

        lower_cmd, rest = _normalize_command(cmd)

        if lower_cmd in ("/start", "/help", "/yardim"):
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

        if lower_cmd == "/memur":
            results = _get_active_ilanlar(ilan_turu="memur", limit=20)
            total_count = (
                max(len(results), _get_active_ilan_count(ilan_turu="memur") or len(results))
                if len(results) == 20
                else len(results)
            )
            suffix = " (ilk 20 gösteriliyor)" if total_count > 20 else ""
            self._dispatch_listing_results(
                chat_id,
                "Şu anda günü geçmemiş kamu memur alım ilanı bulunmuyor.",
                f"🏛️ Güncel <b>{total_count}</b> kamu memur alım ilanı bulundu{suffix}:",
                results,
            )
            return

        if lower_cmd == "/isci":
            results = _get_active_ilanlar(ilan_turu="isci", limit=20)
            total_count = (
                max(len(results), _get_active_ilan_count(ilan_turu="isci") or len(results))
                if len(results) == 20
                else len(results)
            )
            suffix = " (ilk 20 gösteriliyor)" if total_count > 20 else ""
            self._dispatch_listing_results(
                chat_id,
                "Şu anda günü geçmemiş kamu işçi alım ilanı bulunmuyor.",
                f"📢 Güncel <b>{total_count}</b> kamu işçi alım ilanı bulundu{suffix}:",
                results,
            )
            return

        if lower_cmd == "/ilanlar":
            results = _get_active_ilanlar(limit=20)
            total_count = (
                max(len(results), _get_active_ilan_count() or len(results))
                if len(results) == 20
                else len(results)
            )
            suffix = " (ilk 20 gösteriliyor)" if total_count > 20 else ""
            self._dispatch_listing_results(
                chat_id,
                "Şu anda günü geçmemiş aktif ilan bulunmuyor.",
                f"📋 Toplam <b>{total_count}</b> güncel ilan bulundu{suffix}:",
                results,
            )
            return

        if lower_cmd == "/iller":
            counts = _get_active_iller()
            if not counts:
                self._send_text(chat_id, "Şu anda günü geçmemiş aktif ilan bulunmuyor.")
                return
            lines = ["📍 <b>Aktif İlanı Olan İller</b>"]
            for il_name, cnt in sorted(counts, key=lambda x: x[0]):
                lines.append(f"• {html.escape(il_name)}: {cnt} ilan")
            lines.append("\nDetay için: <code>/il il_adi</code>")
            self._send_text(chat_id, "\n".join(lines))
            return

        if lower_cmd == "/il":
            if not rest:
                self._send_text(
                    chat_id, "Lütfen bir il adı yazın. Örnek: <code>/il adana</code>"
                )
                return
            city = rest
        elif lower_cmd.startswith("/"):
            self._send_text(
                chat_id,
                "Bilinmeyen komut. Kullanım:\n• <code>/iller</code>\n• <code>/il adana</code>",
            )
            return
        else:
            city = rest

        results = _get_active_ilanlar(city_query=city, limit=20)
        empty_msg = (
            f"🔍 <b>{html.escape(city)}</b> için günü geçmemiş aktif ilan bulunamadı.\n"
            "Aktif illeri görmek için: <code>/iller</code>"
        )
        if results:
            total_count = (
                max(len(results), _get_active_ilan_count(city_query=city) or len(results))
                if len(results) == 20
                else len(results)
            )
            suffix = " (ilk 20 gösteriliyor)" if total_count > 20 else ""
            header = (
                f"📌 <b>{html.escape(results[0].il)}</b> için günü geçmemiş "
                f"<b>{total_count}</b> ilan bulundu{suffix}:"
            )
        else:
            header = ""
        self._dispatch_listing_results(chat_id, empty_msg, header, results)

    def _poll_once(self) -> bool:
        """Execute a single getUpdates call. Return True on healthy ok=True response."""
        endpoint = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/getUpdates"
        params = {"timeout": 25, "offset": self._offset}
        resp = self._client.get(endpoint, params=params)
        if resp.status_code != 200:
            logger.warning(
                "getUpdates HTTP %s hatası: %s",
                resp.status_code,
                redact_telegram_token(resp.text[:300]),
            )
            return False

        data = resp.json()
        if not data.get("ok"):
            logger.warning("getUpdates ok=False yanıtı: %s", redact_telegram_token(str(data)))
            return False

        for update in data.get("result", []):
            self._offset = update["update_id"] + 1
            message = update.get("message") or update.get("edited_message")
            if not message:
                continue
            chat = message.get("chat") or {}
            chat_id = chat.get("id")
            chat_type = chat.get("type") or "private"
            text = message.get("text") or ""
            if chat_id and text:
                self._handle_message(chat_id, text, chat_type=chat_type)
        return True

    def _poll_loop(self) -> None:
        logger.info("Telegram komut dinleyicisi (getUpdates) başlatıldı.")
        backoff = 3.0
        while not self._stop_event.is_set():
            try:
                ok = self._poll_once()
                if ok:
                    backoff = 3.0
                else:
                    self._stop_event.wait(backoff)
                    backoff = min(backoff * 2.0, 60.0)
            except Exception as exc:
                logger.error("getUpdates polling hatası: %s", redact_telegram_token(str(exc)))
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2.0, 60.0)

    def start(self) -> None:
        if not self.is_configured():
            logger.warning("TELEGRAM_BOT_TOKEN tanımlı değil; komut dinleyicisi başlatılmadı.")
            return
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="telegram_cmds")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        if getattr(self, "_client", None) is not None:
            try:
                self._client.close()
            except Exception:
                pass
        if getattr(self, "notifier", None) is not None:
            try:
                self.notifier.close()
            except Exception:
                pass
        thread = getattr(self, "_thread", None)
        if (
            thread is not None
            and thread.is_alive()
            and threading.current_thread() is not thread
        ):
            thread.join(timeout=5.0)

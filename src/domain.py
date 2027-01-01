import hashlib
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TURKISH_CHAR_MAP: dict[int, str] = str.maketrans(
    {
        "ç": "c",
        "Ç": "C",
        "ğ": "g",
        "Ğ": "G",
        "ı": "i",
        "İ": "I",
        "ö": "o",
        "Ö": "O",
        "ş": "s",
        "Ş": "S",
        "ü": "u",
        "Ü": "U",
    }
)

_NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d{2})\b")
_MONTH_NAME_DATE_RE = re.compile(
    r"\b(\d{1,2})\s+([A-Za-zÇĞİÖŞÜçğıöşü\u0307]+)\s+(20\d{2})\b"
)

_TURKISH_MONTHS: dict[str, int] = {
    "ocak": 1,
    "subat": 2,
    "mart": 3,
    "nisan": 4,
    "mayis": 5,
    "haziran": 6,
    "temmuz": 7,
    "agustos": 8,
    "eylul": 9,
    "ekim": 10,
    "kasim": 11,
    "aralik": 12,
}


def slugify_tr(text: str, max_len: int = 80) -> str:
    """Convert Turkish text to a safe ASCII filename/directory slug."""
    cleaned = (text or "").translate(TURKISH_CHAR_MAP)
    cleaned = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode("ascii")
    cleaned = cleaned.lower().strip()
    cleaned = re.sub(r"[^a-z0-9]+", "_", cleaned)
    cleaned = cleaned.strip("_")
    if not cleaned:
        cleaned = "ilan"
    return cleaned[:max_len].strip("_") or "ilan"


def slugify_city(text: Optional[str], max_len: int = 40) -> Optional[str]:
    """Normalize a city query or name to a slug; return None if empty or non-alphanumeric."""
    if not text:
        return None
    cleaned = text.translate(TURKISH_CHAR_MAP)
    cleaned = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode("ascii")
    cleaned = cleaned.lower().strip()
    cleaned = re.sub(r"[^a-z0-9]+", "_", cleaned).strip("_")
    if not cleaned:
        return None
    result = cleaned[:max_len].strip("_")
    return result or None


def compute_url_hash(url: str) -> str:
    """Return SHA-256 hex digest of a normalized URL."""
    normalized = url.strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def today_tr() -> date:
    """Return today's date in Europe/Istanbul (with UTC+3 fallback when tzdata is absent)."""
    try:
        tz = ZoneInfo("Europe/Istanbul")
    except (ZoneInfoNotFoundError, KeyError):
        tz = timezone(timedelta(hours=3))
    return datetime.now(tz).date()


def _normalize_month_token(token: str) -> str:
    folded = token.translate(TURKISH_CHAR_MAP)
    folded = unicodedata.normalize("NFKD", folded).encode("ascii", "ignore").decode("ascii")
    return folded.lower()


def parse_deadline_date(raw: Optional[str]) -> Optional[date]:
    """
    Extract the last valid calendar date by string position from a deadline string.

    Supports single/double-digit numeric dates (DD.MM.YYYY, D/M/YYYY, DD-MM-YYYY)
    and Turkish or ASCII-folded month names (e.g. '22 Aralık 2026', '5 Subat 2026').
    """
    if not raw:
        return None

    candidates: list[tuple[int, date]] = []

    for match in _NUMERIC_DATE_RE.finditer(raw):
        day_s, month_s, year_s = match.groups()
        try:
            parsed = date(int(year_s), int(month_s), int(day_s))
        except ValueError:
            continue
        candidates.append((match.start(), parsed))

    for match in _MONTH_NAME_DATE_RE.finditer(raw):
        day_s, month_tok, year_s = match.groups()
        month_num = _TURKISH_MONTHS.get(_normalize_month_token(month_tok))
        if month_num is None:
            continue
        try:
            parsed = date(int(year_s), month_num, int(day_s))
        except ValueError:
            continue
        candidates.append((match.start(), parsed))

    if not candidates:
        return None

    return max(candidates, key=lambda item: item[0])[1]


def compute_son_basvuru_date(
    son_basvuru_tarihi: Optional[str],
    basvuru_tarihleri: Optional[str],
) -> Optional[date]:
    """Compute effective deadline date from son_basvuru_tarihi or basvuru_tarihleri."""
    return parse_deadline_date(son_basvuru_tarihi) or parse_deadline_date(basvuru_tarihleri)


def is_listing_active(ilan: object, today: Optional[date] = None) -> bool:
    """Return True if the listing's deadline has not yet passed (or if no parseable date exists)."""
    stored_date = getattr(ilan, "son_basvuru_date", None)
    if isinstance(stored_date, datetime):
        deadline: Optional[date] = stored_date.date()
    elif isinstance(stored_date, date):
        deadline = stored_date
    else:
        deadline = compute_son_basvuru_date(
            getattr(ilan, "son_basvuru_tarihi", None),
            getattr(ilan, "basvuru_tarihleri", None),
        )
    if deadline is None:
        return True
    return deadline >= (today or today_tr())

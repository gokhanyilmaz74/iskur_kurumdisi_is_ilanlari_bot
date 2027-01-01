import re
from typing import Optional

_TR_LOWER_MAP = str.maketrans({"I": "ı", "İ": "i"})
_TR_UPPER_MAP = str.maketrans({"i": "İ", "ı": "I"})
_TELEGRAM_TOKEN_PATH_RE = re.compile(r"/bot[^/\s?'\"<>]+")


def redact_telegram_token(text: Optional[str]) -> str:
    """Redact Telegram Bot API token segments (/bot<TOKEN>/...) from logs and errors."""
    if text is None:
        return ""
    raw = text if isinstance(text, str) else str(text)
    return _TELEGRAM_TOKEN_PATH_RE.sub("/bot<REDACTED>", raw)

CONJUNCTIONS = {"ve", "ile", "için", "de", "da", "ya", "veya"}

UPPER_ABBREVIATIONS = {
    "a.ş.",
    "a.ş",
    "ltd.",
    "ltd",
    "şti.",
    "şti",
    "kpss",
    "işkur",
    "t.c.",
    "t.c",
    "bt",
    "bil",
    "ibb",
    "meb",
    "sgk",
    "pdf",
    "s.s.",
    "k.o.o.",
    "sydv",
    "tcdd",
}


def tr_lower(text: str) -> str:
    """Turkish-aware lowercase (I -> ı, İ -> i)."""
    return text.translate(_TR_LOWER_MAP).lower()


def tr_upper(text: str) -> str:
    """Turkish-aware uppercase (i -> İ, ı -> I)."""
    return text.translate(_TR_UPPER_MAP).upper()


def _tr_capitalize_word(word: str) -> str:
    if not word:
        return word
    return tr_upper(word[0]) + tr_lower(word[1:])


def tr_title_case(text: Optional[str]) -> Optional[str]:
    """
    Normalize Turkish text to Title Case while preserving conjunctions
    (lowercase) and common abbreviations (uppercase).
    """
    if not text:
        return text
    cleaned = " ".join(text.split())
    if not cleaned:
        return cleaned

    tokens = cleaned.split(" ")
    out = []
    for idx, tok in enumerate(tokens):
        # Preserve leading/trailing punctuation around token
        m = re.match(
            r"^([^A-Za-zÇĞİÖŞÜçğıöşüÂâÎîÛû0-9]*)(.*?)([^A-Za-zÇĞİÖŞÜçğıöşüÂâÎîÛû0-9]*)$",
            tok,
        )
        if not m:
            out.append(tok)
            continue
        prefix, core, suffix = m.groups()
        if not core:
            out.append(tok)
            continue

        core_lower = tr_lower(core)
        core_with_dot_lower = tr_lower(core + suffix)

        # Keep known abbreviations uppercase
        if core_with_dot_lower in UPPER_ABBREVIATIONS:
            out.append(prefix + tr_upper(core + suffix))
            continue
        if core_lower in UPPER_ABBREVIATIONS:
            out.append(prefix + tr_upper(core) + suffix)
            continue

        # Keep conjunctions lowercase (except first word)
        if idx > 0 and core_lower in CONJUNCTIONS:
            out.append(prefix + core_lower + suffix)
            continue

        out.append(prefix + _tr_capitalize_word(core) + suffix)

    return " ".join(out)


def clean_kurum_adi(raw: Optional[str]) -> str:
    """
    Strip trailing announcement titles and dates from kurum_adi (e.g.
    'İstanbul Zeytinburnu Belediyesi Zabıta Memuru Alım İlanı 13.01.2026'
    -> 'İstanbul Zeytinburnu Belediyesi') and normalize Turkish casing.
    """
    if not raw:
        return "-"
    s = " ".join(raw.split()).strip()

    # Remove trailing dates (e.g. 13.01.2026, 27/01/2027)
    s = re.sub(r"\s+\d{1,2}[./-]\d{1,2}[./-]20\d{2}\s*$", "", s).strip()

    # Cut off common trailing announcement title suffixes (especially on memur listings)
    s = re.sub(
        r"\s+(?:(?:Zabıta\s+Memuru|İtfaiye\s+Eri|Sözleşmeli\s+(?:Bilişim\s+)?Personel|Memur|Personel|Müfettiş\s+Yardımcılığı|Stajyer\s+Muhasebat\s+Kontrolörlüğü|Devlet\s+Gelir\s+Uzman\s+Yardımcılığı|Vergi\s+Müfettiş\s+Yardımcılığı|Hazine\s+ve\s+Maliye\s+Müfettiş\s+Yardımcılığı)\s+)?(?:Alım\s+İlanı|Sınav\s+İlanı|İlanı)\b.*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()

    # Remove any leftover trailing date or punctuation
    s = re.sub(r"\s+\d{1,2}[./-]\d{1,2}[./-]20\d{2}\s*$", "", s).strip(" -:,;")

    if not s:
        s = raw.strip()

    # Only re-case if ALL CAPS (so already nicely formatted names keep their exact casing)
    letters = [c for c in s if c.isalpha()]
    if letters and sum(1 for c in letters if c == tr_upper(c)) / len(letters) > 0.85:
        s = tr_title_case(s) or s

    return s

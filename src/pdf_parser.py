import base64
import json
import logging
import os
import re
from pathlib import Path
from typing import Dict, Optional

import httpx

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")


def _extract_text_native(pdf_path: Path) -> str:
    """Extract embedded text layer using PyMuPDF (fast, no OCR)."""
    import fitz  # pymupdf

    chunks = []
    with fitz.open(str(pdf_path)) as doc:
        for page in doc[:3]:  # Usually page 1 has EK-1 form
            chunks.append(page.get_text("text") or "")
    return "\n".join(chunks).strip()


def _extract_text_ocr(pdf_path: Path) -> str:
    """
    Render PDF pages to 300 DPI grayscale and run Turkish OCR.
    If key fields are missing on a page, merges a second pass with autocontrast.
    """
    import fitz  # pymupdf
    import pytesseract
    from PIL import Image, ImageOps

    chunks = []
    with fitz.open(str(pdf_path)) as doc:
        for page in doc[:3]:
            pix = page.get_pixmap(dpi=300, colorspace=fitz.csGRAY)
            img = Image.frombytes("L", [pix.width, pix.height], pix.samples)
            raw_text = pytesseract.image_to_string(img, lang="tur", config="--oem 3 --psm 6")
            if raw_text:
                chunks.append(raw_text)

            parsed = parse_fields_from_text(raw_text)
            if not all(parsed.values()):
                img_c = ImageOps.autocontrast(img)
                c_text = pytesseract.image_to_string(img_c, lang="tur", config="--oem 3 --psm 4")
                if c_text:
                    chunks.append(c_text)

    return "\n".join(chunks).strip()


def _clean_value(val: Optional[str], max_len: int = 200) -> Optional[str]:
    if not val:
        return None
    val = re.sub(r"[|_]+", " ", val)
    val = " ".join(val.split()).strip(" :-.,;")
    return val[:max_len] if val else None


def _looks_like_garbage(val: Optional[str]) -> bool:
    """Detect noisy OCR hallucinations like 'r MO MERİ Kİ EA...' or 'LAçki$Says:ı,,*(«'."""
    if not val:
        return True
    # Excess symbols indicate OCR garbled table borders/text
    if re.search(r"[$«»*<>{}\[\]~`^\\]{1,}", val):
        return True
    tokens = val.split()
    if len(tokens) >= 3:
        short_tokens = sum(1 for t in tokens if len(t) <= 2)
        if (short_tokens / len(tokens)) >= 0.55:
            return True
    return False


def _extract_with_gemini_vision(page) -> Dict[str, Optional[str]]:
    """
    Optional fallback using Gemini Vision REST API (free tier friendly).
    Only runs when GEMINI_API_KEY is configured and Tesseract failed/produced garbage.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return {}

    try:
        pix = page.get_pixmap(dpi=150)
        img_b64 = base64.b64encode(pix.tobytes("jpeg")).decode("ascii")

        prompt = (
            "Bu bir İŞKUR Kurumdışı Kamu İşçi Alım İlanı (EK-1) sayfasıdır. "
            "Sadece aşağıdaki 3 alanı oku ve SADECE geçerli JSON döndür (ek açıklama yazma):\n"
            '{"meslek_adi": "...", "acik_is_sayisi": "...", "basvuru_tarihleri": "..."}\n'
            "Bir alan sayfada yoksa null yaz."
        )
        url = f"{GEMINI_API_BASE}/{GEMINI_MODEL}:generateContent"
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": "image/jpeg", "data": img_b64}},
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0,
                "responseMimeType": "application/json",
            },
        }
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp = client.post(url, params={"key": api_key}, json=payload)
        if resp.status_code != 200:
            logger.warning("Gemini Vision HTTP %s: %s", resp.status_code, resp.text[:200])
            return {}

        data = resp.json()
        raw_text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
            .strip()
        )
        if not raw_text:
            return {}

        # Strip optional markdown code fences
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw_text)
        out: Dict[str, Optional[str]] = {}
        for key in ("meslek_adi", "acik_is_sayisi", "basvuru_tarihleri"):
            v = parsed.get(key)
            if v is None or str(v).strip().lower() in ("", "null", "none"):
                out[key] = None
            else:
                out[key] = _clean_value(str(v), max_len=500 if key == "meslek_adi" else 120)
        if out.get("basvuru_tarihleri") and not _is_valid_date_text(out["basvuru_tarihleri"]):
            out["basvuru_tarihleri"] = None
        logger.info("Gemini Vision ile okundu: %s", out)
        return out
    except Exception as exc:
        logger.warning("Gemini Vision fallback hatası: %s", exc)
        return {}


TURKISH_MONTHS_RE = re.compile(
    r"\b(?:ocak|[şs]ubat|mart|nisan|may[ıi]s|haziran|temmuz|a[ğg]ustos|eyl[üu]l|ekim|kas[ıi]m|aral[ıi]k)\b",
    re.IGNORECASE,
)


def _is_valid_date_text(val: Optional[str]) -> bool:
    """Ensure basvuru_tarihleri actually contains a date (not body prose)."""
    if not val:
        return False
    # Reject sentences with too many alphabetic words (e.g. "nde 18 yaşını bitirmiş...")
    has_year = bool(re.search(r"\b20\d{2}\b", val))
    has_month = bool(TURKISH_MONTHS_RE.search(val))
    has_numeric_date = bool(re.search(r"\d{1,2}\s*[./\-,\s]\s*\d{1,2}\s*[./\-,\s]\s*20\d{2}", val))
    if not (has_numeric_date or (has_year and (has_month or re.search(r"\d{1,2}", val)))):
        return False
    return True


def parse_fields_from_text(text: str) -> Dict[str, Optional[str]]:
    """
    Extract Meslek Adı, Açık İş Sayısı, and Başvuru Tarihleri from EK-1 form text.
    Regex patterns tolerate common Turkish OCR glitches (missing accents, spaces, colons).
    """
    result: Dict[str, Optional[str]] = {
        "meslek_adi": None,
        "acik_is_sayisi": None,
        "basvuru_tarihleri": None,
    }
    if not text:
        return result

    # 1. Meslek Adı (also supports Meslek/Ünvan, Kadro/Pozisyon, and standalone "Meslek:")
    m_meslek = re.search(
        r"(?:Mes[l1İi]ek(?:\s*/\s*[ÜUu]nvan|[\s\-]+Ad[ıiİI1l]?)?|Kadro\s*/\s*Pozisyon|Pozisyon)\s*[:;|.\-]+\s*(.+?)(?=\s*\||\s*[lL|]?\s*A[çc][ıiİI1l]?k|\s+Niteli[ğg]|\s+\$|\n|$)",
        text,
        re.IGNORECASE,
    )
    if m_meslek:
        result["meslek_adi"] = _clean_value(m_meslek.group(1), max_len=500)

    # 2. Açık İş Sayısı (tolerate missing spaces like "AçıkİşSayıs: 1" or OCR "ı/l/I" -> "1")
    m_sayi = re.search(
        r"A[çc][ıiİI1l]k[\s\-]*[İIiı1l][şs][\s\-]*Say[ıiİI1l]s[ıiİI1l]?[:;|.\-zZ\s<]*(\d{1,5}|[lIiı])(?=\s|\*|$|\D)",
        text,
        re.IGNORECASE,
    )
    if m_sayi:
        raw_num = m_sayi.group(1).strip()
        result["acik_is_sayisi"] = "1" if raw_num in ("l", "I", "i", "ı") else raw_num

    # 3. Başvuru Tarihleri / Tarihi (only accept values that actually contain a date)
    m_tarih = re.search(
        r"Ba[şs]vuru\s+Tarih(?:leri|i)?\s*[:;|.\-]?\s*([^\n]+)",
        text,
        re.IGNORECASE,
    )
    if m_tarih:
        raw_date = _clean_value(m_tarih.group(1), max_len=120)
        if raw_date and _is_valid_date_text(raw_date):
            # Greedy match to preserve date ranges like "22.12.2026-28.12.2026"
            m_year = re.search(r"(.+\b20\d{2}\b)", raw_date)
            result["basvuru_tarihleri"] = m_year.group(1).strip() if m_year else raw_date

    return result


def extract_ilan_details(pdf_path: Optional[str]) -> Dict[str, Optional[str]]:
    """
    Hybrid per-page extractor: tries native PDF text first, falls back to 300 DPI
    Turkish OCR for scanned pages. If a PDF contains multiple EK-1 forms (pages),
    combines them into a clean bullet list inside `meslek_adi`.
    """
    empty = {"meslek_adi": None, "acik_is_sayisi": None, "basvuru_tarihleri": None}
    if not pdf_path:
        return empty

    path = Path(pdf_path)
    if not path.exists() or path.stat().st_size == 0:
        return empty

    try:
        import fitz  # pymupdf
        import pytesseract
        from PIL import Image, ImageOps

        page_results = []
        with fitz.open(str(path)) as doc:
            for page_idx, page in enumerate(doc[:5]):  # Support up to 5 forms in one PDF
                native_text = (page.get_text("text") or "").strip()
                fields = parse_fields_from_text(native_text) if len(native_text) >= 40 else empty.copy()

                if not any(fields.values()):
                    logger.info("Sayfa %d taranmış görünüyor, OCR uygulanıyor: %s", page_idx + 1, path.name)
                    # Try multiple (dpi, psm, use_autocontrast) passes until all fields are cleanly read
                    strategies = [
                        (200, 6, False),
                        (300, 6, False),
                        (250, 4, True),
                    ]
                    for dpi, psm, use_ac in strategies:
                        pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
                        img = Image.frombytes("L", [pix.width, pix.height], pix.samples)
                        if use_ac:
                            img = ImageOps.autocontrast(img)
                        ocr_text = pytesseract.image_to_string(
                            img, lang="tur", config=f"--oem 3 --psm {psm}"
                        )
                        cand = parse_fields_from_text(ocr_text)
                        for k, v in cand.items():
                            if not v:
                                continue
                            if k == "meslek_adi":
                                if (not fields.get(k) or _looks_like_garbage(fields.get(k))) and not _looks_like_garbage(v):
                                    fields[k] = v
                            elif not fields.get(k):
                                fields[k] = v
                        if all(fields.values()) and not _looks_like_garbage(fields.get("meslek_adi")):
                            break

                    if _looks_like_garbage(fields.get("meslek_adi")):
                        fields["meslek_adi"] = None

                    # Optional Gemini Vision fallback when OCR still missed or garbled fields
                    if not fields.get("meslek_adi") or not fields.get("acik_is_sayisi") or not fields.get("basvuru_tarihleri"):
                        if os.getenv("GEMINI_API_KEY", "").strip():
                            logger.info(
                                "OCR eksik/bozuk kaldı, Gemini Vision fallback deneniyor: %s (sayfa %d)",
                                path.name,
                                page_idx + 1,
                            )
                            g_fields = _extract_with_gemini_vision(page)
                            for k, v in g_fields.items():
                                if v and not fields.get(k):
                                    fields[k] = v

                if any(fields.values()):
                    page_results.append(fields)

        if not page_results:
            logger.info("PDF ayrıştırıldı (%s) | Alan bulunamadı", path.name)
            return empty

        if len(page_results) == 1:
            final = page_results[0]
        else:
            lines = []
            total_open = 0
            has_numeric_open = False
            first_date = None
            for pr in page_results:
                m = pr.get("meslek_adi") or "Belirtilmemiş"
                s = pr.get("acik_is_sayisi")
                t = pr.get("basvuru_tarihleri")
                if t and not first_date:
                    first_date = t
                if s and s.isdigit():
                    total_open += int(s)
                    has_numeric_open = True
                line = f"• {m}"
                if s:
                    line += f" — {s} kişi"
                if t:
                    line += f" ({t})"
                lines.append(line)

            final = {
                "meslek_adi": "\n".join(lines)[:500],
                "acik_is_sayisi": str(total_open) if has_numeric_open else None,
                "basvuru_tarihleri": first_date,
            }

        logger.info(
            "PDF ayrıştırıldı (%s) | Pozisyon: %d | Meslek: %s | Sayı: %s | Tarih: %s",
            path.name,
            len(page_results),
            (final["meslek_adi"] or "-").replace("\n", " | "),
            final["acik_is_sayisi"] or "-",
            final["basvuru_tarihleri"] or "-",
        )
        return final
    except Exception as exc:
        logger.warning("PDF içerik ayrıştırma hatası (%s): %s", path.name, exc)
        return empty

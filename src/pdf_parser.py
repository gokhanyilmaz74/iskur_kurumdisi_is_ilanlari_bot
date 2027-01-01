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
        headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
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
        resp = None
        for attempt in range(1, 4):
            with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
                resp = client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                break
            if resp.status_code in (429, 503) and attempt < 3:
                logger.warning("Gemini Vision HTTP %s (deneme %d/3) — yeniden denenecek", resp.status_code, attempt)
                import time as _time
                _time.sleep(2 * attempt)
                continue
            break
        if resp is None or resp.status_code != 200:
            logger.warning("Gemini Vision HTTP %s: %s", resp.status_code if resp else "NONE", (resp.text[:200] if resp else ""))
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
        if not isinstance(parsed, dict):
            logger.warning("Gemini Vision beklenmeyen JSON tipi döndürdü: %s", type(parsed).__name__)
            return {}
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
        has_gemini = bool(os.getenv("GEMINI_API_KEY", "").strip())
        with fitz.open(str(path)) as doc:
            for page_idx, page in enumerate(doc[:5]):  # Support up to 5 forms in one PDF
                fields = empty.copy()

                # Priority 1: Gemini Vision (when GEMINI_API_KEY is configured)
                if has_gemini:
                    logger.info("Gemini Vision ile okunuyor: %s (sayfa %d)", path.name, page_idx + 1)
                    g_fields = _extract_with_gemini_vision(page)
                    for k, v in g_fields.items():
                        if v:
                            fields[k] = v

                # Priority 2: Native PDF text (if Gemini was skipped or missed fields)
                if not all(fields.values()):
                    native_text = (page.get_text("text") or "").strip()
                    if len(native_text) >= 40:
                        n_fields = parse_fields_from_text(native_text)
                        for k, v in n_fields.items():
                            if v and not fields.get(k):
                                fields[k] = v

                # Priority 3: Local Tesseract OCR fallback (if still missing/empty)
                if not any(fields.values()):
                    logger.info("Sayfa %d için lokal Tesseract OCR uygulanıyor: %s", page_idx + 1, path.name)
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


def _extract_memur_with_gemini_vision(page) -> Dict[str, Optional[str]]:
    """Extract structured memur recruitment fields from a single PDF page via Gemini Vision."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return {}

    try:
        pix = page.get_pixmap(dpi=150)
        img_b64 = base64.b64encode(pix.tobytes("jpeg")).decode("ascii")

        prompt = (
            "Bu bir İŞKUR Kamu Memur Alım İlanı sayfasıdır. "
            "Sayfadaki bilgileri oku ve SADECE geçerli JSON döndür (ek açıklama yazma):\n"
            '{"kurum_adi": "...", "meslek_adi": "...", "acik_is_sayisi": "...", '
            '"basvuru_tarihleri": "...", "kpss_bilgisi": "...", "egitim_sartlari": "...", '
            '"ozel_sartlar": "..."}\n'
            "- Birden fazla kadro/pozisyon varsa `meslek_adi` alanını madde listesi olarak yaz "
            "(ör. \"• Zabıta Memuru (Erkek) — 27 kişi (P93 / 70)\\n• Zabıta Memuru (Kadın) — 3 kişi (P93 / 70)\").\n"
            "- `acik_is_sayisi` toplam alınacak kişi sayısını (sadece rakam) içersin.\n"
            "- `basvuru_tarihleri` örn: \"11.01.2027 - 13.01.2027\".\n"
            "- Sayfada olmayan bilgileri kesinlikle uydurma; `null` yaz."
        )
        url = f"{GEMINI_API_BASE}/{GEMINI_MODEL}:generateContent"
        headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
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
        resp = None
        for attempt in range(1, 4):
            with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
                resp = client.post(url, headers=headers, json=payload)
            if resp.status_code == 200:
                break
            if resp.status_code in (429, 503) and attempt < 3:
                logger.warning("Gemini Vision (memur) HTTP %s (deneme %d/3) — yeniden denenecek", resp.status_code, attempt)
                import time as _time
                _time.sleep(2 * attempt)
                continue
            break
        if resp is None or resp.status_code != 200:
            logger.warning("Gemini Vision (memur) HTTP %s: %s", resp.status_code if resp else "NONE", (resp.text[:200] if resp else ""))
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

        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            logger.warning("Gemini Vision (memur) beklenmeyen JSON tipi döndürdü: %s", type(parsed).__name__)
            return {}
        out: Dict[str, Optional[str]] = {}
        limits = {
            "kurum_adi": 500,
            "meslek_adi": 500,
            "acik_is_sayisi": 50,
            "basvuru_tarihleri": 120,
            "kpss_bilgisi": 200,
            "egitim_sartlari": 500,
            "ozel_sartlar": 500,
        }
        for key, max_len in limits.items():
            v = parsed.get(key)
            if v is None or str(v).strip().lower() in ("", "null", "none"):
                out[key] = None
            elif key == "meslek_adi":
                out[key] = str(v).strip()[:max_len]
            else:
                out[key] = _clean_value(str(v), max_len=max_len)
        if out.get("basvuru_tarihleri") and not _is_valid_date_text(out["basvuru_tarihleri"]):
            out["basvuru_tarihleri"] = None
        logger.info("Gemini Vision (memur) ile okundu: %s", out)
        return out
    except Exception as exc:
        logger.warning("Gemini Vision (memur) fallback hatası: %s", exc)
        return {}


def parse_memur_fields_from_text(text: str) -> Dict[str, Optional[str]]:
    """Regex fallback for native/OCR text of memur recruitment announcements."""
    out: Dict[str, Optional[str]] = {
        "meslek_adi": None,
        "acik_is_sayisi": None,
        "basvuru_tarihleri": None,
        "kpss_bilgisi": None,
        "egitim_sartlari": None,
        "ozel_sartlar": None,
    }
    if not text:
        return out

    # Kadro unvanı
    m_kadro = re.search(
        r"(?:Kadro\s+Unvan[ıi]|Pozisyon\s*/\s*Unvan|Unvan[ıi])\s*[:;|.\-]+\s*([^\n]{2,120})",
        text,
        re.IGNORECASE,
    )
    if m_kadro:
        out["meslek_adi"] = _clean_value(m_kadro.group(1), max_len=500)

    # KPSS puan türü / taban puanı (e.g. P93, P3, P94 + 70)
    m_kpss = re.search(r"\b(P(?:3|93|94))\b[^\d]{0,20}(\d{2,3})\b", text, re.IGNORECASE)
    if m_kpss:
        out["kpss_bilgisi"] = f"{m_kpss.group(1).upper()} / En az {m_kpss.group(2)} puan"

    # Başvuru tarihleri
    m_tarih = re.search(
        r"(\d{1,2}[./]\d{1,2}[./]20\d{2}\s*[-–—]\s*\d{1,2}[./]\d{1,2}[./]20\d{2})",
        text,
    )
    if m_tarih:
        out["basvuru_tarihleri"] = _clean_value(m_tarih.group(1), max_len=120)

    # Eğitim şartı
    m_egitim = re.search(
        r"([^\n]{0,120}(?:lisans|önlisans|ortaöğretim|lise)\s+program[^\n]{0,80})",
        text,
        re.IGNORECASE,
    )
    if m_egitim:
        out["egitim_sartlari"] = _clean_value(m_egitim.group(1), max_len=500)

    return out


def extract_memur_details(pdf_path: Optional[str]) -> Dict[str, Optional[str]]:
    """
    Hybrid extractor for Kamu Memur Alım İlanları PDFs.
    Priority: 1) Gemini Vision  2) Native PyMuPDF text  3) Local Tesseract OCR.
    """
    empty: Dict[str, Optional[str]] = {
        "meslek_adi": None,
        "acik_is_sayisi": None,
        "basvuru_tarihleri": None,
        "kpss_bilgisi": None,
        "egitim_sartlari": None,
        "ozel_sartlar": None,
    }
    if not pdf_path:
        return empty

    path = Path(pdf_path)
    if not path.exists() or path.stat().st_size == 0:
        return empty

    try:
        import fitz  # pymupdf
        import pytesseract
        from PIL import Image

        merged = empty.copy()
        has_gemini = bool(os.getenv("GEMINI_API_KEY", "").strip())

        with fitz.open(str(path)) as doc:
            for page_idx, page in enumerate(doc[:5]):
                # Priority 1: Gemini Vision
                if has_gemini:
                    logger.info("Gemini Vision (memur) ile okunuyor: %s (sayfa %d)", path.name, page_idx + 1)
                    g_fields = _extract_memur_with_gemini_vision(page)
                    for k, v in g_fields.items():
                        if k == "kurum_adi":
                            continue
                        if v and not merged.get(k):
                            merged[k] = v

                # Priority 2: Native PDF text
                if not all(merged.get(k) for k in ("meslek_adi", "basvuru_tarihleri", "kpss_bilgisi")):
                    native_text = (page.get_text("text") or "").strip()
                    if len(native_text) >= 40:
                        n_fields = parse_memur_fields_from_text(native_text)
                        for k, v in n_fields.items():
                            if v and not merged.get(k):
                                merged[k] = v

                # Priority 3: Tesseract OCR fallback
                if not merged.get("meslek_adi") and not merged.get("basvuru_tarihleri"):
                    pix = page.get_pixmap(dpi=200, colorspace=fitz.csGRAY)
                    img = Image.frombytes("L", [pix.width, pix.height], pix.samples)
                    ocr_text = pytesseract.image_to_string(img, lang="tur", config="--oem 3 --psm 6")
                    o_fields = parse_memur_fields_from_text(ocr_text)
                    for k, v in o_fields.items():
                        if v and not merged.get(k):
                            merged[k] = v

        logger.info(
            "Memur PDF ayrıştırıldı (%s) | Kadro: %s | Sayı: %s | Tarih: %s | KPSS: %s",
            path.name,
            (merged["meslek_adi"] or "-").replace("\n", " | ")[:120],
            merged["acik_is_sayisi"] or "-",
            merged["basvuru_tarihleri"] or "-",
            merged["kpss_bilgisi"] or "-",
        )
        return merged
    except Exception as exc:
        logger.warning("Memur PDF ayrıştırma hatası (%s): %s", path.name, exc)
        return empty

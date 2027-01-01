import base64
from contextlib import nullcontext
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import httpx

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
_INITIAL_GEMINI_MODEL = GEMINI_MODEL

ISCI_FIELD_LIMITS: Dict[str, int] = {
    "meslek_adi": 500,
    "acik_is_sayisi": 50,
    "basvuru_tarihleri": 120,
}

MEMUR_FIELD_LIMITS: Dict[str, int] = {
    "meslek_adi": 500,
    "acik_is_sayisi": 50,
    "basvuru_tarihleri": 120,
    "kpss_bilgisi": 200,
    "egitim_sartlari": 500,
    "ozel_sartlar": 500,
}

OCR_STRATEGIES: Tuple[Tuple[int, int, bool], ...] = (
    (200, 6, False),
    (300, 6, False),
    (250, 4, True),
)


def get_gemini_model() -> str:
    """Return active Gemini model name, honoring module overrides and runtime env."""
    if GEMINI_MODEL != _INITIAL_GEMINI_MODEL:
        return (GEMINI_MODEL or "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    return os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"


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
    alpha_tokens = [t for t in val.split() if any(ch.isalpha() for ch in t)]
    if len(alpha_tokens) >= 3:
        short_tokens = sum(1 for t in alpha_tokens if len(t) <= 2)
        if (short_tokens / len(alpha_tokens)) >= 0.55:
            return True
    return False


def _join_lines_within_limit(lines: Sequence[str], max_len: int = 500) -> Optional[str]:
    """Join lines at line boundaries without exceeding max_len."""
    kept: List[str] = []
    current_len = 0
    for line in lines:
        if not line:
            continue
        sep = 1 if kept else 0
        if current_len + sep + len(line) <= max_len:
            kept.append(line)
            current_len += sep + len(line)
        elif not kept:
            kept.append(line[:max_len].rstrip())
            break
        else:
            break
    return "\n".join(kept) if kept else None


def _strip_bullet_prefix(line: str) -> str:
    return re.sub(r"^(?:[•\-\*]+\s*)+", "", line.strip()).strip()


def _extract_candidate_text(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    first_candidate = candidates[0]
    if not isinstance(first_candidate, dict):
        return ""
    content = first_candidate.get("content")
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list) or not parts:
        return ""
    first_part = parts[0]
    if not isinstance(first_part, dict):
        return ""
    return str(first_part.get("text") or "").strip()


def _render_page_pixmap(
    page,
    target_dpi: int,
    *,
    colorspace=None,
    max_dim_px: int = 4096,
    max_total_pixels: int = 16_777_216,
):
    """Render a PDF page at target_dpi while bounding output dimensions and total pixels."""
    rect = getattr(page, "rect", None)
    rect_w = getattr(rect, "width", None)
    rect_h = getattr(rect, "height", None)

    effective_dpi = target_dpi
    if (
        isinstance(rect_w, (int, float))
        and not isinstance(rect_w, bool)
        and isinstance(rect_h, (int, float))
        and not isinstance(rect_h, bool)
        and rect_w > 0
        and rect_h > 0
    ):
        min_w = rect_w / 72.0
        min_h = rect_h / 72.0
        if min_w > max_dim_px or min_h > max_dim_px or (min_w * min_h) > max_total_pixels:
            raise ValueError("PDF sayfa boyutu güvenli piksel sınırını aşıyor")

        est_w = rect_w * (target_dpi / 72.0)
        est_h = rect_h * (target_dpi / 72.0)
        safe_dim = max(1, max_dim_px - 1)
        dim_scale = (
            min(1.0, safe_dim / est_w, safe_dim / est_h)
            if (est_w > max_dim_px or est_h > max_dim_px)
            else 1.0
        )
        scaled_area = (est_w * dim_scale) * (est_h * dim_scale)
        safe_area = max(1, max_total_pixels - max_dim_px)
        area_scale = (safe_area / scaled_area) ** 0.5 if scaled_area > max_total_pixels else 1.0
        effective_dpi = max(1, int(target_dpi * dim_scale * area_scale))

    if colorspace is not None:
        pix = page.get_pixmap(dpi=effective_dpi, colorspace=colorspace)
    else:
        pix = page.get_pixmap(dpi=effective_dpi)

    pix_w = getattr(pix, "width", None)
    pix_h = getattr(pix, "height", None)
    if (
        isinstance(pix_w, (int, float))
        and not isinstance(pix_w, bool)
        and isinstance(pix_h, (int, float))
        and not isinstance(pix_h, bool)
    ):
        if pix_w > max_dim_px or pix_h > max_dim_px or (pix_w * pix_h) > max_total_pixels:
            raise ValueError("Render edilen PDF görseli piksel sınırını aşıyor")

    return pix


def _call_gemini_vision(
    page,
    prompt: str,
    field_limits: Dict[str, int],
    *,
    raw_fields: Sequence[str] = (),
    label: str = "isci",
    client: Optional[httpx.Client] = None,
) -> Dict[str, Optional[str]]:
    """Call Gemini Vision REST API with retries and structured JSON normalization."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return {}

    try:
        pix = _render_page_pixmap(page, 150)
        img_b64 = base64.b64encode(pix.tobytes("jpeg")).decode("ascii")

        url = f"{GEMINI_API_BASE}/{get_gemini_model()}:generateContent"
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
        client_cm = nullcontext(client) if client is not None else httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0)
        )
        with client_cm as http_client:
            for attempt in range(1, 4):
                try:
                    resp = http_client.post(url, headers=headers, json=payload)
                except httpx.RequestError as req_exc:
                    if attempt < 3:
                        logger.warning(
                            "Gemini Vision (%s) ağ hatası (deneme %d/3): %s — yeniden denenecek",
                            label,
                            attempt,
                            req_exc,
                        )
                        time.sleep(2 * attempt)
                        continue
                    raise
                if resp.status_code == 200:
                    break
                if resp.status_code in (429, 503) and attempt < 3:
                    logger.warning(
                        "Gemini Vision (%s) HTTP %s (deneme %d/3) — yeniden denenecek",
                        label,
                        resp.status_code,
                        attempt,
                    )
                    time.sleep(2 * attempt)
                    continue
                break

        if resp is None or resp.status_code != 200:
            logger.warning(
                "Gemini Vision (%s) HTTP %s: %s",
                label,
                resp.status_code if resp else "NONE",
                (resp.text[:200] if resp else ""),
            )
            return {}

        data = resp.json()
        raw_text = _extract_candidate_text(data)
        if not raw_text:
            return {}

        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            logger.warning("Gemini Vision (%s) beklenmeyen JSON tipi döndürdü: %s", label, type(parsed).__name__)
            return {}

        out: Dict[str, Optional[str]] = {}
        raw_field_set = set(raw_fields)
        for key, max_len in field_limits.items():
            v = parsed.get(key)
            if v is None or str(v).strip().lower() in ("", "null", "none"):
                out[key] = None
            elif key in raw_field_set:
                out[key] = str(v).strip()[:max_len] or None
            else:
                out[key] = _clean_value(str(v), max_len=max_len)

        if out.get("basvuru_tarihleri") and not _is_valid_date_text(out["basvuru_tarihleri"]):
            out["basvuru_tarihleri"] = None
        logger.info("Gemini Vision (%s) ile okundu: %s", label, out)
        return out
    except (httpx.RequestError, httpx.HTTPStatusError, json.JSONDecodeError, ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
        logger.warning("Gemini Vision (%s) fallback hatası: %s", label, exc)
        return {}


def _extract_with_gemini_vision(page, client: Optional[httpx.Client] = None) -> Dict[str, Optional[str]]:
    """Optional Gemini Vision extractor for İŞKUR EK-1 işçi pages."""
    prompt = (
        "Bu bir İŞKUR Kurumdışı Kamu İşçi Alım İlanı (EK-1) sayfasıdır. "
        "Sadece aşağıdaki 3 alanı oku ve SADECE geçerli JSON döndür (ek açıklama yazma):\n"
        '{"meslek_adi": "...", "acik_is_sayisi": "...", "basvuru_tarihleri": "..."}\n'
        "Bir alan sayfada yoksa null yaz."
    )
    return _call_gemini_vision(
        page,
        prompt,
        ISCI_FIELD_LIMITS,
        label="isci",
        client=client,
    )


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

    # 2. Açık İş Sayısı (tolerate missing spaces like "AçıkİşSayıs: 1" or OCR "ı/l/L/I" -> "1")
    m_sayi = re.search(
        r"A[çc][ıiİI1l]k[\s\-]*[İIiı1l][şs][\s\-]*Say[ıiİI1l]s[ıiİI1l]?(?:[:;|.\-<]+\s*|\s+)(\d{1,5}|[lLIiı])(?=\s|\*|$|[^A-Za-zÇĞİÖŞÜçğıöşü0-9])",
        text,
        re.IGNORECASE,
    )
    if m_sayi:
        raw_num = m_sayi.group(1).strip()
        result["acik_is_sayisi"] = "1" if raw_num in ("l", "L", "I", "i", "ı") else raw_num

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
    Hybrid per-page extractor: tries Gemini Vision (if configured), then native PDF text,
    then local Tesseract OCR for scanned pages. Multi-page EK-1 forms are combined into
    a bullet list inside `meslek_adi`.
    """
    empty: Dict[str, Optional[str]] = {
        "meslek_adi": None,
        "acik_is_sayisi": None,
        "basvuru_tarihleri": None,
    }
    if not pdf_path:
        return empty

    path = Path(pdf_path)
    if not path.exists() or path.stat().st_size == 0:
        return empty

    try:
        import fitz  # pymupdf
        import pytesseract
        from PIL import Image, ImageOps
    except ImportError as exc:
        logger.warning("PDF kütüphanesi yüklenemedi (%s): %s", path.name, exc)
        return empty

    tesseract_err = getattr(pytesseract, "TesseractError", RuntimeError)

    try:
        page_results: List[Dict[str, Optional[str]]] = []
        has_gemini = bool(os.getenv("GEMINI_API_KEY", "").strip())
        client_cm = (
            httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
            if has_gemini
            else nullcontext(None)
        )

        with client_cm as gemini_client, fitz.open(str(path)) as doc:
            for page_idx, page in enumerate(doc[:5]):  # Support up to 5 forms in one PDF
                fields = empty.copy()

                # Priority 1: Gemini Vision (when GEMINI_API_KEY is configured)
                if has_gemini:
                    logger.info("Gemini Vision ile okunuyor: %s (sayfa %d)", path.name, page_idx + 1)
                    g_fields = _extract_with_gemini_vision(page, client=gemini_client)
                    for k, v in g_fields.items():
                        if v:
                            fields[k] = v
                    if _looks_like_garbage(fields.get("meslek_adi")):
                        fields["meslek_adi"] = None

                # Priority 2: Native PDF text (if Gemini was skipped or missed fields)
                if not all(fields.values()):
                    native_text = (page.get_text("text") or "").strip()
                    if len(native_text) >= 40:
                        n_fields = parse_fields_from_text(native_text)
                        for k, v in n_fields.items():
                            if v and not fields.get(k):
                                fields[k] = v
                        if _looks_like_garbage(fields.get("meslek_adi")):
                            fields["meslek_adi"] = None

                # Priority 3: Local Tesseract OCR fallback when key fields missing or garbage
                if (
                    not fields.get("meslek_adi")
                    or not fields.get("acik_is_sayisi")
                    or _looks_like_garbage(fields.get("meslek_adi"))
                ):
                    logger.info("Sayfa %d için lokal Tesseract OCR uygulanıyor: %s", page_idx + 1, path.name)
                    for dpi, psm, use_ac in OCR_STRATEGIES:
                        try:
                            pix = _render_page_pixmap(page, dpi, colorspace=fitz.csGRAY)
                            img = Image.frombytes("L", [pix.width, pix.height], pix.samples)
                            if use_ac:
                                img = ImageOps.autocontrast(img)
                            ocr_text = pytesseract.image_to_string(
                                img, lang="tur", config=f"--oem 3 --psm {psm}", timeout=30
                            )
                        except ValueError as pix_exc:
                            logger.warning(
                                "Sayfa %d piksel sınırı nedeniyle OCR atlandı (%s): %s",
                                page_idx + 1,
                                path.name,
                                pix_exc,
                            )
                            break
                        except (RuntimeError, tesseract_err) as ocr_exc:
                            logger.warning(
                                "Sayfa %d OCR stratejisi başarısız (dpi=%s, psm=%s, %s): %s",
                                page_idx + 1,
                                dpi,
                                psm,
                                path.name,
                                ocr_exc,
                            )
                            continue
                        cand = parse_fields_from_text(ocr_text)
                        for k, v in cand.items():
                            if not v:
                                continue
                            if k == "meslek_adi":
                                if (
                                    not fields.get(k) or _looks_like_garbage(fields.get(k))
                                ) and not _looks_like_garbage(v):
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
            lines: List[str] = []
            total_open = 0
            has_numeric_open = False
            first_date: Optional[str] = None
            for pr in page_results:
                m = _strip_bullet_prefix(pr.get("meslek_adi") or "") or "Belirtilmemiş"
                s = pr.get("acik_is_sayisi")
                t = pr.get("basvuru_tarihleri")
                if t and not first_date:
                    first_date = t
                if s and s.strip().isdigit():
                    total_open += int(s.strip())
                    has_numeric_open = True
                line = f"• {m}"
                if s:
                    line += f" — {s} kişi"
                if t:
                    line += f" ({t})"
                lines.append(line)

            final = {
                "meslek_adi": _join_lines_within_limit(lines, max_len=500),
                "acik_is_sayisi": str(total_open)[:50] if has_numeric_open else None,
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
    except (OSError, ValueError, RuntimeError, TypeError, LookupError, httpx.RequestError, httpx.HTTPStatusError, tesseract_err) as exc:
        logger.warning("PDF içerik ayrıştırma hatası (%s): %s", path.name, exc)
        return empty


def _extract_memur_with_gemini_vision(page, client: Optional[httpx.Client] = None) -> Dict[str, Optional[str]]:
    """Extract structured memur recruitment fields from a single PDF page via Gemini Vision."""
    prompt = (
        "Bu bir İŞKUR Kamu Memur Alım İlanı sayfasıdır. "
        "Sayfadaki bilgileri oku ve SADECE geçerli JSON döndür (ek açıklama yazma):\n"
        '{"meslek_adi": "...", "acik_is_sayisi": "...", '
        '"basvuru_tarihleri": "...", "kpss_bilgisi": "...", "egitim_sartlari": "...", '
        '"ozel_sartlar": "..."}\n'
        "- Birden fazla kadro/pozisyon varsa `meslek_adi` alanını madde listesi olarak yaz "
        "(ör. \"• Zabıta Memuru (Erkek) — 27 kişi (P93 / 70)\\n• Zabıta Memuru (Kadın) — 3 kişi (P93 / 70)\").\n"
        "- `acik_is_sayisi` toplam alınacak kişi sayısını (sadece rakam) içersin.\n"
        "- `basvuru_tarihleri` örn: \"11.01.2027 - 13.01.2027\".\n"
        "- Sayfada olmayan bilgileri kesinlikle uydurma; `null` yaz."
    )
    return _call_gemini_vision(
        page,
        prompt,
        MEMUR_FIELD_LIMITS,
        raw_fields=("meslek_adi",),
        label="memur",
        client=client,
    )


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

    # Kadro / açık iş sayısı
    m_sayi = re.search(
        r"(?:Toplam\s+Kadro(?:\s+Say[ıi]s[ıi]|\s+Adedi)?|Kadro\s+(?:Say[ıi]s[ıi]|Adedi)|(?:Al[ıi]nacak\s+)?(?:Personel|Memur)\s+Say[ıi]s[ıi]|A[çc][ıi]k\s+[İIi]ş\s+Say[ıi]s[ıi])\s*[:;|.\-]?\s*(\d{1,5})\b",
        text,
        re.IGNORECASE,
    )
    if not m_sayi:
        m_sayi = re.search(
            r"\b(\d{1,4})\s+(?:adet|ki[şs]i)\s+(?:memur|personel|kadro|zab[ıi]ta|itfaiye|s[öo]zle[şs]meli)\b",
            text,
            re.IGNORECASE,
        )
    if m_sayi:
        out["acik_is_sayisi"] = m_sayi.group(1).strip()[:50]

    # KPSS puan türü / taban puanı (e.g. P93, P3, P94 + 70)
    m_kpss = re.search(r"\b(P(?:3|93|94))\b[^\n\d]{0,40}(\d{2,3})\b", text, re.IGNORECASE)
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

    # Özel şartlar
    m_ozel = re.search(
        r"(?:Ba[şs]vuru\s+[ÖO]zel\s+[ŞS]artlar[ıi]|Aranan\s+[ÖO]zel\s+[ŞS]artlar|[ÖO]zel\s+[ŞS]artlar)\s*(?:[:;|.\-]+\s*([^\n]{5,500})|[:;|.\-]*\s*\n\s*(?!(?:Genel\s+[ŞS]artlar|Ba[şs]vuru\s+Tarih|E[ğg]itim)\b)([^\n]{5,500}))",
        text,
        re.IGNORECASE,
    )
    if m_ozel:
        raw_ozel = m_ozel.group(1) or m_ozel.group(2)
        out["ozel_sartlar"] = _clean_value(raw_ozel, max_len=500)

    return out


def _dedup_join(values: Sequence[Optional[str]], sep: str, max_len: int) -> Optional[str]:
    unique: List[str] = []
    seen = set()
    for val in values:
        if not val:
            continue
        cleaned = val.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique.append(cleaned)
    if not unique:
        return None
    if sep == "\n":
        return _join_lines_within_limit(unique, max_len=max_len)
    joined = sep.join(unique)
    return joined[:max_len] if joined else None


def _merge_memur_pages(page_results: List[Dict[str, Optional[str]]]) -> Dict[str, Optional[str]]:
    if len(page_results) == 1:
        single = dict(page_results[0])
        if single.get("meslek_adi") and "\n" in single["meslek_adi"]:
            lines: List[str] = []
            seen = set()
            for raw_line in single["meslek_adi"].splitlines():
                stripped = _strip_bullet_prefix(raw_line)
                if not stripped:
                    continue
                bullet_line = f"• {stripped}"
                if bullet_line not in seen:
                    seen.add(bullet_line)
                    lines.append(bullet_line)
            single["meslek_adi"] = _join_lines_within_limit(lines, max_len=500)
        return single

    meslek_lines: List[str] = []
    seen_meslek = set()
    total_open = 0
    has_numeric_open = False
    first_non_numeric_open: Optional[str] = None
    first_date: Optional[str] = None

    for pr in page_results:
        raw_m = pr.get("meslek_adi")
        if raw_m:
            for raw_line in raw_m.splitlines():
                stripped = _strip_bullet_prefix(raw_line)
                if not stripped:
                    continue
                bullet_line = f"• {stripped}"
                if bullet_line not in seen_meslek:
                    seen_meslek.add(bullet_line)
                    meslek_lines.append(bullet_line)

        s = pr.get("acik_is_sayisi")
        if s:
            s_clean = s.strip()
            if s_clean.isdigit():
                total_open += int(s_clean)
                has_numeric_open = True
            elif first_non_numeric_open is None:
                first_non_numeric_open = s_clean[:50]

        t = pr.get("basvuru_tarihleri")
        if t and not first_date:
            first_date = t[:120]

    return {
        "meslek_adi": _join_lines_within_limit(meslek_lines, max_len=500),
        "acik_is_sayisi": str(total_open)[:50] if has_numeric_open else first_non_numeric_open,
        "basvuru_tarihleri": first_date,
        "kpss_bilgisi": _dedup_join([pr.get("kpss_bilgisi") for pr in page_results], " | ", 200),
        "egitim_sartlari": _dedup_join([pr.get("egitim_sartlari") for pr in page_results], "\n", 1000),
        "ozel_sartlar": _dedup_join([pr.get("ozel_sartlar") for pr in page_results], "\n", 1000),
    }


def extract_memur_details(pdf_path: Optional[str]) -> Dict[str, Optional[str]]:
    """
    Hybrid extractor for Kamu Memur Alım İlanları PDFs.
    Priority: 1) Gemini Vision  2) Native PyMuPDF text  3) Multi-strategy Tesseract OCR.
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
        from PIL import Image, ImageOps
    except ImportError as exc:
        logger.warning("Memur PDF kütüphanesi yüklenemedi (%s): %s", path.name, exc)
        return empty

    tesseract_err = getattr(pytesseract, "TesseractError", RuntimeError)

    try:
        page_results: List[Dict[str, Optional[str]]] = []
        has_gemini = bool(os.getenv("GEMINI_API_KEY", "").strip())
        client_cm = (
            httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
            if has_gemini
            else nullcontext(None)
        )

        with client_cm as gemini_client, fitz.open(str(path)) as doc:
            for page_idx, page in enumerate(doc[:5]):
                page_fields = empty.copy()

                # Priority 1: Gemini Vision
                if has_gemini:
                    logger.info("Gemini Vision (memur) ile okunuyor: %s (sayfa %d)", path.name, page_idx + 1)
                    g_fields = _extract_memur_with_gemini_vision(page, client=gemini_client)
                    for k, v in g_fields.items():
                        if v and k in page_fields:
                            page_fields[k] = v
                    if _looks_like_garbage(page_fields.get("meslek_adi")):
                        page_fields["meslek_adi"] = None

                # Priority 2: Native PDF text
                if not all(page_fields.get(k) for k in ("meslek_adi", "basvuru_tarihleri", "kpss_bilgisi")):
                    native_text = (page.get_text("text") or "").strip()
                    if len(native_text) >= 40:
                        n_fields = parse_memur_fields_from_text(native_text)
                        for k, v in n_fields.items():
                            if v and not page_fields.get(k):
                                page_fields[k] = v
                        if _looks_like_garbage(page_fields.get("meslek_adi")):
                            page_fields["meslek_adi"] = None

                # Priority 3: Multi-strategy Tesseract OCR fallback
                if (
                    not page_fields.get("meslek_adi")
                    or not page_fields.get("basvuru_tarihleri")
                    or _looks_like_garbage(page_fields.get("meslek_adi"))
                ):
                    logger.info("Memur sayfa %d için lokal Tesseract OCR uygulanıyor: %s", page_idx + 1, path.name)
                    for dpi, psm, use_ac in OCR_STRATEGIES:
                        try:
                            pix = _render_page_pixmap(page, dpi, colorspace=fitz.csGRAY)
                            img = Image.frombytes("L", [pix.width, pix.height], pix.samples)
                            if use_ac:
                                img = ImageOps.autocontrast(img)
                            ocr_text = pytesseract.image_to_string(
                                img, lang="tur", config=f"--oem 3 --psm {psm}", timeout=30
                            )
                        except ValueError as pix_exc:
                            logger.warning(
                                "Memur sayfa %d piksel sınırı nedeniyle OCR atlandı (%s): %s",
                                page_idx + 1,
                                path.name,
                                pix_exc,
                            )
                            break
                        except (RuntimeError, tesseract_err) as ocr_exc:
                            logger.warning(
                                "Memur sayfa %d OCR stratejisi başarısız (dpi=%s, psm=%s, %s): %s",
                                page_idx + 1,
                                dpi,
                                psm,
                                path.name,
                                ocr_exc,
                            )
                            continue
                        cand = parse_memur_fields_from_text(ocr_text)
                        for k, v in cand.items():
                            if not v:
                                continue
                            if k == "meslek_adi":
                                if (
                                    not page_fields.get(k) or _looks_like_garbage(page_fields.get(k))
                                ) and not _looks_like_garbage(v):
                                    page_fields[k] = v
                            elif not page_fields.get(k):
                                page_fields[k] = v
                        if all(
                            page_fields.get(k)
                            for k in ("meslek_adi", "basvuru_tarihleri", "kpss_bilgisi")
                        ) and not _looks_like_garbage(page_fields.get("meslek_adi")):
                            break

                    if _looks_like_garbage(page_fields.get("meslek_adi")):
                        page_fields["meslek_adi"] = None

                if any(page_fields.values()):
                    page_results.append(page_fields)

        if not page_results:
            logger.info("Memur PDF ayrıştırıldı (%s) | Alan bulunamadı", path.name)
            return empty

        merged = _merge_memur_pages(page_results)
        logger.info(
            "Memur PDF ayrıştırıldı (%s) | Sayfa: %d | Kadro: %s | Sayı: %s | Tarih: %s | KPSS: %s",
            path.name,
            len(page_results),
            (merged["meslek_adi"] or "-").replace("\n", " | ")[:120],
            merged["acik_is_sayisi"] or "-",
            merged["basvuru_tarihleri"] or "-",
            merged["kpss_bilgisi"] or "-",
        )
        return merged
    except (OSError, ValueError, RuntimeError, TypeError, LookupError, httpx.RequestError, httpx.HTTPStatusError, tesseract_err) as exc:
        logger.warning("Memur PDF ayrıştırma hatası (%s): %s", path.name, exc)
        return empty

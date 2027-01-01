import argparse
from contextlib import nullcontext
import json
import logging
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
import httpx
from sqlalchemy import or_, select

load_dotenv()

from src.database import Ilan, get_session, init_db  # noqa: E402
from src.domain import compute_son_basvuru_date, parse_deadline_date  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("cleanup_db")

BATCH_SIZE = 25

PROMPT_TEMPLATE = """Aşağıdaki JSON dizisi, İŞKUR kamu işçi (`isci`) ve kamu memur (`memur`) alım ilanlarına ait veritabanı kayıtlarıdır.
Bazı alanlarda OCR hataları, gereksiz meslek kodları, bozuk karakterler veya tarih yerine düz metin bulunuyor.

Her kayıt için `ilan_turu` alanını dikkate alarak şu kurallarla alanları standartlaştır:
1. `meslek_adi`:
   - Varsa OCR/yazım hatalarını Türkçe bağlama göre düzelt (ör. "Makna Mühendisi" -> "Makine Mühendisi", "Midmar" -> "Mimar").
   - Başındaki/sonundaki gereksiz sayısal meslek kodlarını ve bozuk önekleri temizle (ör. "3257.05--iİş Sağlığı ve Güvenliği" -> "İş Sağlığı ve Güvenliği").
   - Birden fazla pozisyon varsa "• Meslek — Sayı kişi" biçimini koru, sadece yazımları temizle.
   - `ilan_turu` "memur" ise ve kayıtta `kpss_bilgisi` verilmişse bu bilgi yalnızca salt okunur bağlamdır; `kpss_bilgisi` alanını değiştirme/döndürme, `meslek_adi` içindeki parantezli KPSS puan bilgilerini (ör. "(P3 / 70)", "(P93 / 70)", "(KPSSP48 / 80)") silme, aynen koru.
   - Tamamen anlamsız veya meslek olmayan çöp metinse `null` döndür.
2. `acik_is_sayisi`:
   - Sadece rakamsal değer döndür (ör. "1", "12"). OCR'dan "ı", "l", "I" gelmişse "1" yap.
   - Sayı bulunmuyorsa veya anlamsızsa `null` döndür.
3. `basvuru_tarihleri`:
   - Tüm tarihleri `GG.AA.YYYY` veya aralık ise `GG.AA.YYYY - GG.AA.YYYY` formatına getir.
   - OCR hatalarını düzelt (ör. "22/L2/2026 - 24/12/2026" -> "22.12.2026 - 24.12.2026", "2112202673122026 >< vuru Tarihleri: 21.12.2026-23.12.2026" -> "21.12.2026 - 23.12.2026").
   - Tarih içermeyen düz cümleleri (ör. "nde 18 yaşını bitirmiş...", "Başvuru Adresi...") `null` döndür.

Yalnızca aynı `id` değerlerine sahip bir JSON dizisi döndür (`kpss_bilgisi` alanını döndürme):
[{"id": 1, "meslek_adi": "...", "acik_is_sayisi": "...", "basvuru_tarihleri": "..."}]

Kayıtlar:
"""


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


def _strip_code_fences(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _call_gemini_batch(
    api_key: str,
    model: str,
    batch_items: List[dict],
    max_retries: int = 3,
    client: Optional[httpx.Client] = None,
) -> List[dict]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "systemInstruction": {"parts": [{"text": PROMPT_TEMPLATE}]},
        "contents": [{"parts": [{"text": json.dumps(batch_items, ensure_ascii=False)}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}

    client_cm = (
        nullcontext(client)
        if client is not None
        else httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
    )

    with client_cm as http_client:
        for attempt in range(1, max_retries + 1):
            try:
                resp = http_client.post(url, headers=headers, json=payload)
            except httpx.RequestError as exc:
                logger.warning(
                    "Gemini ağ hatası (deneme %d/%d, %d kayıt): %s",
                    attempt,
                    max_retries,
                    len(batch_items),
                    exc,
                )
                if attempt < max_retries:
                    time.sleep(3 * attempt)
                    continue
                return []

            if resp.status_code == 200:
                try:
                    data = resp.json()
                    raw_text = _extract_candidate_text(data)
                    if not raw_text:
                        return []
                    text = _strip_code_fences(raw_text)
                    if not text:
                        return []
                    result = json.loads(text)
                    return result if isinstance(result, list) else []
                except json.JSONDecodeError as exc:
                    logger.warning(
                        "Gemini JSON ayrıştırma hatası (deneme %d/%d, %d kayıt): %s",
                        attempt,
                        max_retries,
                        len(batch_items),
                        exc,
                    )
                    if attempt < max_retries:
                        time.sleep(3 * attempt)
                        continue
                    return []

            logger.warning(
                "Gemini HTTP %s (deneme %d/%d, %d kayıt): %s",
                resp.status_code,
                attempt,
                max_retries,
                len(batch_items),
                resp.text[:200],
            )
            if resp.status_code in (429, 503) and attempt < max_retries:
                time.sleep(3 * attempt)
                continue
            return []
    return []


def _norm(val: Any) -> Optional[str]:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    return s if s and s.lower() != "null" else None


def run_cleanup(
    batch_size: int = BATCH_SIZE,
    dry_run: bool = False,
    only_il_slug: Optional[str] = None,
) -> int:
    """Standardize uncleaned DB records in batches using Gemini and mark them as cleaned."""
    if batch_size < 1:
        raise ValueError("batch_size en az 1 olmalıdır.")

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.warning("GEMINI_API_KEY tanımlı değil; Gemini temizleme atlandı.")
        return 0
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

    stmt = (
        select(Ilan)
        .where(
            Ilan.gemini_temizlendi.is_(False),
            or_(
                Ilan.meslek_adi.is_not(None),
                Ilan.acik_is_sayisi.is_not(None),
                Ilan.basvuru_tarihleri.is_not(None),
            ),
        )
        .order_by(Ilan.id.asc())
    )
    if only_il_slug:
        stmt = stmt.where(Ilan.il_slug == only_il_slug)

    with get_session() as read_session:
        db_rows = list(read_session.execute(stmt).scalars().all())
        snapshots: List[Dict[str, Any]] = [
            {
                "id": int(r.id),
                "ilan_turu": r.ilan_turu or "isci",
                "il": r.il,
                "meslek_adi": r.meslek_adi,
                "acik_is_sayisi": r.acik_is_sayisi,
                "basvuru_tarihleri": r.basvuru_tarihleri,
                "son_basvuru_tarihi": r.son_basvuru_tarihi,
                "kpss_bilgisi": r.kpss_bilgisi,
            }
            for r in db_rows
        ]

    if not snapshots:
        logger.info("Gemini temizleme bekleyen kayıt yok.")
        return 0

    logger.info(
        "Kontrol edilecek toplam kayıt: %d (paket boyutu: %d, dry_run=%s, il_slug=%s)",
        len(snapshots),
        batch_size,
        dry_run,
        only_il_slug or "*",
    )

    updated_count = 0
    idx = 0
    current_size = batch_size
    min_batch_size = min(5, batch_size)
    batch_no = 0

    with httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0)) as client:
        while idx < len(snapshots):
            chunk = snapshots[idx : idx + current_size]
            chunk_by_id = {snap["id"]: snap for snap in chunk}
            batch_no += 1

            batch_items: List[Dict[str, Any]] = []
            for snap in chunk:
                item_payload: Dict[str, Any] = {
                    "id": snap["id"],
                    "ilan_turu": snap["ilan_turu"],
                    "meslek_adi": snap["meslek_adi"],
                    "acik_is_sayisi": snap["acik_is_sayisi"],
                    "basvuru_tarihleri": snap["basvuru_tarihleri"],
                }
                if snap["ilan_turu"] == "memur":
                    item_payload["kpss_bilgisi"] = snap["kpss_bilgisi"]
                batch_items.append(item_payload)

            logger.info(
                "Paket %d Gemini'ye gönderiliyor (%d kayıt, kalan: %d)...",
                batch_no,
                len(chunk),
                len(snapshots) - idx,
            )
            try:
                cleaned = _call_gemini_batch(
                    api_key, model, batch_items, max_retries=3, client=client
                )
            except Exception as exc:
                logger.warning("Paket hatası: %s", exc)
                cleaned = []

            valid_items: List[tuple[int, Dict[str, Any]]] = []
            seen_ids: set[int] = set()
            for item in cleaned:
                if not isinstance(item, dict):
                    continue
                raw_id = item.get("id")
                if isinstance(raw_id, bool):
                    continue
                if isinstance(raw_id, int):
                    row_id = raw_id
                elif isinstance(raw_id, str) and raw_id.strip().isdigit():
                    row_id = int(raw_id.strip())
                else:
                    continue
                if row_id not in chunk_by_id or row_id in seen_ids:
                    continue
                seen_ids.add(row_id)
                valid_items.append((row_id, item))

            if not valid_items:
                if current_size > min_batch_size:
                    new_size = max(min_batch_size, current_size // 2)
                    logger.warning(
                        "Paket başarısız oldu veya geçerli kayıt dönmedi, paket boyutu küçültülüyor: %d -> %d",
                        current_size,
                        new_size,
                    )
                    current_size = new_size
                    time.sleep(2.0)
                    continue
                logger.warning(
                    "Minimum paket boyutunda (%d) da geçerli sonuç alınamadı; bu dilim sonraki döngüye bırakılıyor.",
                    min_batch_size,
                )
                idx += len(chunk)
                time.sleep(2.0)
                continue

            idx += len(chunk)
            current_size = batch_size

            pending_updates: List[tuple[int, Optional[str], Optional[str], Optional[str]]] = []
            for row_id, item in valid_items:
                snap = chunk_by_id[row_id]
                new_meslek = _norm(item.get("meslek_adi"))
                new_sayi = _norm(item.get("acik_is_sayisi"))
                new_tarih = _norm(item.get("basvuru_tarihleri"))

                if new_meslek and len(new_meslek) > 500:
                    new_meslek = new_meslek[:500]
                if new_sayi is not None:
                    if new_sayi in ("ı", "l", "I"):
                        new_sayi = "1"
                    elif not re.fullmatch(r"\d{1,5}", new_sayi):
                        new_sayi = None
                if new_tarih is not None:
                    if len(new_tarih) > 120:
                        new_tarih = new_tarih[:120]
                    alpha_words = [
                        w
                        for w in re.findall(r"[A-Za-zÇĞİÖŞÜçğıöşü]+", new_tarih)
                        if len(w) > 2
                    ]
                    if parse_deadline_date(new_tarih) is None or len(alpha_words) > 4:
                        new_tarih = None

                diffs = []
                if new_meslek != snap["meslek_adi"]:
                    diffs.append(f"meslek: {snap['meslek_adi']!r} -> {new_meslek!r}")
                if new_sayi != snap["acik_is_sayisi"]:
                    diffs.append(f"sayı: {snap['acik_is_sayisi']!r} -> {new_sayi!r}")
                if new_tarih != snap["basvuru_tarihleri"]:
                    diffs.append(f"tarih: {snap['basvuru_tarihleri']!r} -> {new_tarih!r}")

                if diffs:
                    logger.info("id=%s (%s) | %s", row_id, snap["il"], " ; ".join(diffs))
                    updated_count += 1

                pending_updates.append((row_id, new_meslek, new_sayi, new_tarih))

            if not dry_run and pending_updates:
                with get_session() as write_session:
                    for row_id, new_meslek, new_sayi, new_tarih in pending_updates:
                        ilan = write_session.get(Ilan, row_id)
                        if not ilan:
                            continue
                        ilan.meslek_adi = new_meslek
                        ilan.acik_is_sayisi = new_sayi
                        ilan.basvuru_tarihleri = new_tarih
                        ilan.son_basvuru_date = compute_son_basvuru_date(
                            ilan.son_basvuru_tarihi, new_tarih
                        )
                        ilan.gemini_temizlendi = True

            time.sleep(1.5)

    logger.info("Tamamlandı | Değişen kayıt: %d (dry_run=%s)", updated_count, dry_run)
    return updated_count


def main() -> None:
    parser = argparse.ArgumentParser(
        description="DB'deki meslek/sayı/tarih alanlarını Gemini ile standartlaştır."
    )
    parser.add_argument("--dry-run", action="store_true", help="DB'ye yazmadan sadece değişiklikleri göster.")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE, help="Paket boyutu (varsayılan: 25).")
    args = parser.parse_args()

    init_db()
    run_cleanup(batch_size=args.batch_size, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

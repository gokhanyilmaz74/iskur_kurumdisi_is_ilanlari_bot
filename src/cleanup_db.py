import argparse
import json
import logging
import os
import sys
import time
from typing import List

import httpx
from sqlalchemy import or_, select

from src.database import Ilan, get_session, init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("cleanup_db")

BATCH_SIZE = 25

PROMPT_TEMPLATE = """Aşağıdaki JSON dizisi, İŞKUR kamu işçi alım ilanlarına ait veritabanı kayıtlarıdır.
Bazı alanlarda OCR hataları, gereksiz meslek kodları, bozuk karakterler veya tarih yerine düz metin bulunuyor.

Her kayıt için şu kurallarla alanları standartlaştır:
1. `meslek_adi`:
   - Varsa OCR/yazım hatalarını Türkçe bağlama göre düzelt (ör. "Makna Mühendisi" -> "Makine Mühendisi", "Midmar" -> "Mimar").
   - Başındaki/sonundaki gereksiz sayısal meslek kodlarını ve bozuk önekleri temizle (ör. "3257.05--iİş Sağlığı ve Güvenliği" -> "İş Sağlığı ve Güvenliği").
   - Birden fazla pozisyon varsa "• Meslek — Sayı kişi" biçimini koru, sadece yazımları temizle.
   - Memur kadrolarında parantez içinde KPSS puan bilgisi varsa (ör. "(P3 / 70)", "(P93 / 70)", "(KPSSP48 / 80)") silme, aynen koru.
   - Tamamen anlamsız veya meslek olmayan çöp metinse `null` döndür.
2. `acik_is_sayisi`:
   - Sadece rakamsal değer döndür (ör. "1", "12"). OCR'dan "ı", "l", "I" gelmişse "1" yap.
   - Sayı bulunmuyorsa veya anlamsızsa `null` döndür.
3. `basvuru_tarihleri`:
   - Tüm tarihleri `GG.AA.YYYY` veya aralık ise `GG.AA.YYYY - GG.AA.YYYY` formatına getir.
   - OCR hatalarını düzelt (ör. "22/L2/2026 - 24/12/2026" -> "22.12.2026 - 24.12.2026", "2112202673122026 >< vuru Tarihleri: 21.12.2026-23.12.2026" -> "21.12.2026 - 23.12.2026").
   - Tarih içermeyen düz cümleleri (ör. "nde 18 yaşını bitirmiş...", "Başvuru Adresi...") `null` döndür.

Yalnızca aynı `id` değerlerine sahip bir JSON dizisi döndür:
[{"id": 1, "meslek_adi": "...", "acik_is_sayisi": "...", "basvuru_tarihleri": "..."}]

Kayıtlar:
"""


def _call_gemini_batch(
    api_key: str, model: str, batch_items: List[dict], max_retries: int = 3
) -> List[dict]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    prompt = PROMPT_TEMPLATE + json.dumps(batch_items, ensure_ascii=False)
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    for attempt in range(1, max_retries + 1):
        with httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0)) as client:
            resp = client.post(url, headers=headers, json=payload)
        if resp.status_code == 200:
            data = resp.json()
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
            if not text:
                return []
            result = json.loads(text)
            return result if isinstance(result, list) else []

        logger.warning(
            "Gemini HTTP %s (deneme %d/%d, %d kayıt): %s",
            resp.status_code,
            attempt,
            max_retries,
            len(batch_items),
            resp.text[:200],
        )
        if resp.status_code in (429, 503) and attempt < max_retries:
            wait_sec = 3 * attempt
            time.sleep(wait_sec)
            continue
        return []
    return []


def _norm(val) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s and s.lower() != "null" else None


def run_cleanup(batch_size: int = BATCH_SIZE, dry_run: bool = False) -> int:
    """Standardize uncleaned DB records in batches using Gemini and mark them as cleaned."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.warning("GEMINI_API_KEY tanımlı değil; Gemini temizleme atlandı.")
        return 0
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

    updated_count = 0

    with get_session() as session:
        rows = list(
            session.execute(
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
            .scalars()
            .all()
        )
        if not rows:
            logger.info("Gemini temizleme bekleyen kayıt yok.")
            return 0

        by_id = {r.id: r for r in rows}
        total_batches = (len(rows) + batch_size - 1) // batch_size
        logger.info(
            "Kontrol edilecek toplam kayıt: %d (paket boyutu: %d, dry_run=%s)",
            len(rows),
            batch_size,
            dry_run,
        )

        idx = 0
        current_size = batch_size
        batch_no = 0
        while idx < len(rows):
            chunk = rows[idx : idx + current_size]
            batch_no += 1
            batch_items = [
                {
                    "id": r.id,
                    "meslek_adi": r.meslek_adi,
                    "acik_is_sayisi": r.acik_is_sayisi,
                    "basvuru_tarihleri": r.basvuru_tarihleri,
                }
                for r in chunk
            ]
            logger.info(
                "Paket %d Gemini'ye gönderiliyor (%d kayıt, kalan: %d)...",
                batch_no,
                len(chunk),
                len(rows) - idx,
            )
            try:
                cleaned = _call_gemini_batch(api_key, model, batch_items, max_retries=3)
            except Exception as exc:
                logger.warning("Paket hatası: %s", exc)
                cleaned = []

            if not cleaned:
                # Shrink batch size on failure (25 -> 12 -> 6 -> 5) and retry same slice
                if current_size > 5:
                    new_size = max(5, current_size // 2)
                    logger.warning(
                        "Paket başarısız oldu, paket boyutu küçültülüyor: %d -> %d",
                        current_size,
                        new_size,
                    )
                    current_size = new_size
                    time.sleep(2.0)
                    continue
                # Already at minimum batch size (5); advance so we don't loop forever
                logger.warning("Minimum paket boyutunda (5) da hata alındı; bu dilim sonraki döngüye bırakılıyor.")
                idx += len(chunk)
                time.sleep(2.0)
                continue

            idx += len(chunk)

            returned_ids = set()
            for item in cleaned:
                row_id = item.get("id")
                ilan = by_id.get(row_id)
                if not ilan:
                    continue
                returned_ids.add(row_id)

                new_meslek = _norm(item.get("meslek_adi"))
                new_sayi = _norm(item.get("acik_is_sayisi"))
                new_tarih = _norm(item.get("basvuru_tarihleri"))

                if new_meslek and len(new_meslek) > 500:
                    new_meslek = new_meslek[:500]
                if new_sayi and len(new_sayi) > 50:
                    new_sayi = new_sayi[:50]
                if new_tarih and len(new_tarih) > 120:
                    new_tarih = new_tarih[:120]

                diffs = []
                if new_meslek != ilan.meslek_adi:
                    diffs.append(f"meslek: {ilan.meslek_adi!r} -> {new_meslek!r}")
                if new_sayi != ilan.acik_is_sayisi:
                    diffs.append(f"sayı: {ilan.acik_is_sayisi!r} -> {new_sayi!r}")
                if new_tarih != ilan.basvuru_tarihleri:
                    diffs.append(f"tarih: {ilan.basvuru_tarihleri!r} -> {new_tarih!r}")

                if diffs:
                    logger.info("id=%s (%s) | %s", ilan.id, ilan.il, " ; ".join(diffs))
                    updated_count += 1
                    if not dry_run:
                        ilan.meslek_adi = new_meslek
                        ilan.acik_is_sayisi = new_sayi
                        ilan.basvuru_tarihleri = new_tarih

                if not dry_run:
                    ilan.gemini_temizlendi = True

            if not dry_run:
                session.commit()
            time.sleep(1.5)

    logger.info("Tamamlandı | Değişen kayıt: %d (dry_run=%s)", updated_count, dry_run)
    return updated_count


def main() -> None:
    parser = argparse.ArgumentParser(description="DB'deki meslek/sayı/tarih alanlarını Gemini ile standartlaştır.")
    parser.add_argument("--dry-run", action="store_true", help="DB'ye yazmadan sadece değişiklikleri göster.")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE, help="Paket boyutu (varsayılan: 25).")
    args = parser.parse_args()

    init_db()
    run_cleanup(batch_size=args.batch_size, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

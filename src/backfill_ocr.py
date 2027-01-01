import logging
import sys
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from sqlalchemy import or_, select

load_dotenv()

from src.database import Ilan, get_session, init_db, mark_telegram_sent  # noqa: E402
from src.domain import compute_son_basvuru_date  # noqa: E402
from src.notifier import TelegramNotifier  # noqa: E402
from src.pdf_parser import extract_ilan_details, extract_memur_details  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("backfill_ocr")


def _snapshot_ilan(ilan: Ilan) -> Dict[str, Any]:
    return {
        "id": int(ilan.id),
        "ilan_turu": ilan.ilan_turu or "isci",
        "il": ilan.il,
        "ilce": ilan.ilce,
        "kurum_adi": ilan.kurum_adi,
        "baslik": ilan.baslik,
        "yayin_tarihi": ilan.yayin_tarihi,
        "son_basvuru_tarihi": ilan.son_basvuru_tarihi,
        "son_basvuru_date": ilan.son_basvuru_date,
        "meslek_adi": ilan.meslek_adi,
        "acik_is_sayisi": ilan.acik_is_sayisi,
        "basvuru_tarihleri": ilan.basvuru_tarihleri,
        "kpss_bilgisi": ilan.kpss_bilgisi,
        "egitim_sartlari": ilan.egitim_sartlari,
        "ozel_sartlar": ilan.ozel_sartlar,
        "pdf_url": ilan.pdf_url,
        "dosya_yolu": ilan.dosya_yolu,
        "telegram_gonderildi": bool(ilan.telegram_gonderildi),
    }


def _truncate(value: Optional[str], max_len: int) -> Optional[str]:
    if value is None:
        return None
    return value[:max_len]


def run_backfill(notifier: Optional[TelegramNotifier] = None) -> Dict[str, int]:
    """Re-parse incomplete/corrupted records from disk PDFs outside open DB transactions."""
    own_notifier = notifier is None
    active_notifier = notifier or TelegramNotifier()
    updated = 0
    skipped = 0
    sent = 0

    try:
        stmt = (
            select(Ilan)
            .where(
                Ilan.dosya_yolu.is_not(None),
                or_(
                    Ilan.meslek_adi.is_(None),
                    Ilan.meslek_adi == "",
                    Ilan.meslek_adi.like("%Belirtilmemiş%"),
                    Ilan.acik_is_sayisi == "ı",
                ),
            )
            .order_by(Ilan.id.asc())
        )
        with get_session() as read_session:
            rows = list(read_session.execute(stmt).scalars().all())
            snapshots: List[Dict[str, Any]] = [_snapshot_ilan(r) for r in rows]

        logger.info("Güncellenecek kayıt sayısı: %d", len(snapshots))

        for snap in snapshots:
            ilan_turu = snap["ilan_turu"]
            details = (
                extract_memur_details(snap["dosya_yolu"])
                if ilan_turu == "memur"
                else extract_ilan_details(snap["dosya_yolu"])
            )
            updates: Dict[str, Any] = {}

            new_meslek = _truncate(details.get("meslek_adi"), 500)
            if new_meslek and new_meslek != snap["meslek_adi"]:
                updates["meslek_adi"] = new_meslek

            new_sayi = _truncate(details.get("acik_is_sayisi"), 50)
            if new_sayi and (not snap["acik_is_sayisi"] or snap["acik_is_sayisi"] == "ı"):
                updates["acik_is_sayisi"] = new_sayi

            new_tarih = _truncate(details.get("basvuru_tarihleri"), 120)
            if new_tarih and not snap["basvuru_tarihleri"]:
                updates["basvuru_tarihleri"] = new_tarih

            if ilan_turu == "memur":
                new_kpss = _truncate(details.get("kpss_bilgisi"), 200)
                if new_kpss and new_kpss != snap["kpss_bilgisi"]:
                    updates["kpss_bilgisi"] = new_kpss

                new_egitim = details.get("egitim_sartlari")
                if new_egitim and new_egitim != snap["egitim_sartlari"]:
                    updates["egitim_sartlari"] = new_egitim

                new_ozel = details.get("ozel_sartlar")
                if new_ozel and new_ozel != snap["ozel_sartlar"]:
                    updates["ozel_sartlar"] = new_ozel

            if not updates:
                skipped += 1
                continue

            with get_session() as write_session:
                ilan = write_session.get(Ilan, snap["id"])
                if not ilan:
                    skipped += 1
                    continue
                for key, val in updates.items():
                    setattr(ilan, key, val)
                ilan.son_basvuru_date = compute_son_basvuru_date(
                    ilan.son_basvuru_tarihi, ilan.basvuru_tarihleri
                )
                ilan.gemini_temizlendi = False
                write_session.flush()
                notify_snap = _snapshot_ilan(ilan)

            updated += 1
            logger.info("Güncellendi: id=%s il=%s", snap["id"], snap["il"])

            if active_notifier.is_configured() and not notify_snap["telegram_gonderildi"]:
                if active_notifier.send_ilan(SimpleNamespace(**notify_snap)):
                    with get_session() as mark_session:
                        mark_telegram_sent(mark_session, snap["id"])
                    sent += 1
    finally:
        if own_notifier and hasattr(active_notifier, "close"):
            active_notifier.close()

    logger.info(
        "Tamamlandı | Güncellenen: %d | Gönderilen: %d | Değişmeyen: %d",
        updated,
        sent,
        skipped,
    )
    return {"updated": updated, "sent": sent, "skipped": skipped}


def main() -> None:
    init_db()
    run_backfill()


if __name__ == "__main__":
    main()

import logging
import sys

from sqlalchemy import or_, select

from src.database import Ilan, get_session, init_db
from src.notifier import TelegramNotifier
from src.pdf_parser import extract_ilan_details

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("backfill_ocr")


def main() -> None:
    init_db()
    notifier = TelegramNotifier()
    updated = 0
    skipped = 0
    sent = 0

    with get_session() as session:
        rows = list(
            session.execute(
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
            .scalars()
            .all()
        )
        logger.info("Güncellenecek kayıt sayısı: %d", len(rows))

        for ilan in rows:
            details = extract_ilan_details(ilan.dosya_yolu)
            changed = False

            if details.get("meslek_adi") and details["meslek_adi"] != ilan.meslek_adi:
                ilan.meslek_adi = details["meslek_adi"]
                changed = True
            if details.get("acik_is_sayisi") and (
                not ilan.acik_is_sayisi or ilan.acik_is_sayisi == "ı"
            ):
                ilan.acik_is_sayisi = details["acik_is_sayisi"]
                changed = True
            if details.get("basvuru_tarihleri") and not ilan.basvuru_tarihleri:
                ilan.basvuru_tarihleri = details["basvuru_tarihleri"]
                changed = True

            if changed:
                session.commit()
                updated += 1
                logger.info("Güncellendi: id=%s il=%s", ilan.id, ilan.il)
                if notifier.is_configured():
                    if notifier.send_ilan(ilan):
                        sent += 1
            else:
                skipped += 1

    logger.info("Tamamlandı | Güncellenen: %d | Gönderilen: %d | Değişmeyen: %d", updated, sent, skipped)


if __name__ == "__main__":
    main()

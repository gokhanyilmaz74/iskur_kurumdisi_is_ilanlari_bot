import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import List, Tuple

from apscheduler.schedulers.blocking import BlockingScheduler
from dotenv import load_dotenv

from src.database import (
    create_ilan,
    get_pending_notifications,
    get_session,
    ilan_exists,
    init_db,
    log_error,
    mark_telegram_sent,
)
from src.bot_commands import TelegramCommandListener
from src.notifier import TelegramNotifier
from src.pdf_parser import extract_ilan_details, extract_memur_details
from src.scraper import (
    IskurScraper,
    LISTING_URL,
    MEMUR_LISTING_URL,
    WafBlockedError,
    polite_sleep,
)

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("iskur_bot")


def run_check_cycle() -> None:
    """Run one full scrape, save, download, and Telegram notification cycle."""
    started_at = datetime.now(timezone.utc)
    logger.info("=== İŞKUR Tarama Döngüsü Başladı ===")

    scraper = IskurScraper()
    notifier = TelegramNotifier()

    total_found = 0
    total_new = 0
    total_duplicates = 0
    total_errors = 0
    total_notify_failed = 0
    sent_count = 0
    force_resend = os.getenv("FORCE_RESEND", "false").strip().lower() in ("1", "true", "yes")
    if force_resend:
        logger.info("FORCE_RESEND=true aktif: mevcut kayıtlar da Telegram'a yeniden gönderilecek.")

    def _send_pending_notifications(limit: int = 200) -> int:
        nonlocal total_notify_failed
        if not notifier.is_configured():
            return 0
        sent = 0
        try:
            with get_session() as session:
                pending = get_pending_notifications(session, limit=limit)
                if pending:
                    logger.info("Telegram bekleyen bildirim sayısı: %d", len(pending))
                for ilan in pending:
                    ok = notifier.send_ilan(ilan)
                    if ok:
                        mark_telegram_sent(session, ilan.id)
                        session.commit()
                        sent += 1
                    else:
                        total_notify_failed += 1
        except Exception as notify_exc:
            nonlocal total_errors
            total_errors += 1
            logger.exception("Telegram bildirim kuyruğu işlenirken hata: %s", notify_exc)
        return sent

    def _process_province(
        province_name: str, province_url: str, ilan_turu: str = "isci"
    ) -> Tuple[int, int, int]:
        """Process a single province. Raises on province-level fetch/WAF errors."""
        found = 0
        new_count = 0
        errors = 0

        if ilan_turu == "memur":
            items = scraper.parse_memur_province_page(province_name, province_url)
        else:
            items = scraper.parse_province_page(province_name, province_url)
        found += len(items)

        for item in items:
            pdf_hash = item["pdf_url_hash"]
            try:
                with get_session() as session:
                    already_exists = ilan_exists(session, pdf_hash)
                    if already_exists and not force_resend:
                        nonlocal total_duplicates
                        total_duplicates += 1
                        continue

                if already_exists and force_resend:
                    # Force re-send existing DB record (and re-run PDF parsing if fields missing)
                    with get_session() as session:
                        from sqlalchemy import select
                        from src.database import Ilan
                        existing = session.execute(
                            select(Ilan).where(Ilan.pdf_url_hash == pdf_hash).limit(1)
                        ).scalar_one_or_none()
                        if existing:
                            if not existing.dosya_yolu:
                                try:
                                    polite_sleep(1.0, 2.0)
                                    existing.dosya_yolu = scraper.download_pdf(item, referer=province_url)
                                    session.flush()
                                except Exception as dl_exc:
                                    logger.warning(
                                        "PDF tekrar indirilemedi (%s - %s): %s",
                                        province_name,
                                        item["pdf_url"],
                                        dl_exc,
                                    )
                            if existing.dosya_yolu:
                                details = (
                                    extract_memur_details(existing.dosya_yolu)
                                    if ilan_turu == "memur"
                                    else extract_ilan_details(existing.dosya_yolu)
                                )
                                existing.meslek_adi = details.get("meslek_adi")
                                existing.acik_is_sayisi = details.get("acik_is_sayisi")
                                existing.basvuru_tarihleri = details.get("basvuru_tarihleri")
                                if ilan_turu == "memur":
                                    existing.kpss_bilgisi = details.get("kpss_bilgisi")
                                    existing.egitim_sartlari = details.get("egitim_sartlari")
                                    existing.ozel_sartlar = details.get("ozel_sartlar")
                                session.flush()
                            if notifier.is_configured():
                                if notifier.send_ilan(existing):
                                    nonlocal sent_count
                                    sent_count += 1
                    continue

                dosya_yolu = None
                try:
                    polite_sleep(1.5, 3.5)
                    dosya_yolu = scraper.download_pdf(item, referer=province_url)
                except Exception as dl_exc:
                    errors += 1
                    msg = f"PDF indirilemedi: {dl_exc}"
                    logger.error("%s (%s - %s)", msg, province_name, item["pdf_url"])
                    log_error(msg, modul=f"scraper.{ilan_turu}.download_pdf", il=province_name, url=item["pdf_url"])

                item["dosya_yolu"] = dosya_yolu

                if dosya_yolu:
                    details = (
                        extract_memur_details(dosya_yolu)
                        if ilan_turu == "memur"
                        else extract_ilan_details(dosya_yolu)
                    )
                    item.update(details)

                with get_session() as session:
                    if not ilan_exists(session, pdf_hash):
                        create_ilan(session, item)
                        new_count += 1
                        logger.info(
                            "Yeni [%s] ilan kaydedildi: il=%s kurum=%s",
                            ilan_turu,
                            item["il"],
                            (item.get("kurum_adi") or "")[:60],
                        )
            except Exception as item_exc:
                errors += 1
                msg = f"İlan işlenirken hata: {item_exc}"
                logger.exception("%s (%s)", msg, province_name)
                log_error(msg, modul=f"main.{ilan_turu}.item", il=province_name, url=item.get("pdf_url"))

        return found, new_count, errors

    def _scan_category(ilan_turu: str) -> None:
        nonlocal total_found, total_new, total_errors, sent_count
        listing_url = MEMUR_LISTING_URL if ilan_turu == "memur" else LISTING_URL
        failed_provinces: List[Tuple[str, str]] = []

        try:
            provinces = (
                scraper.fetch_memur_province_links()
                if ilan_turu == "memur"
                else scraper.fetch_province_links()
            )
        except Exception as exc:
            total_errors += 1
            msg = f"[{ilan_turu}] Ana sayfadan il listesi alınamadı: {exc}"
            logger.exception(msg)
            log_error(msg, modul=f"scraper.{ilan_turu}.fetch_province_links", url=listing_url)
            return

        # Pass 1: Scan all active provinces; skip failed ones to retry later
        for idx, (province_name, province_url) in enumerate(provinces, start=1):
            try:
                if idx > 1:
                    polite_sleep(2.0, 5.0)
                f_cnt, n_cnt, e_cnt = _process_province(province_name, province_url, ilan_turu=ilan_turu)
                total_found += f_cnt
                total_new += n_cnt
                total_errors += e_cnt
                if n_cnt > 0:
                    sent_count += _send_pending_notifications()
            except WafBlockedError as waf_exc:
                total_errors += 1
                failed_provinces.append((province_name, province_url))
                msg = f"[{ilan_turu}] {waf_exc} — Sıradaki ile geçiliyor, döngü sonunda tekrar denenecek."
                logger.warning(msg)
                log_error(msg, seviye="WARNING", modul=f"scraper.{ilan_turu}.waf", il=province_name, url=province_url)
            except Exception as prov_exc:
                total_errors += 1
                failed_provinces.append((province_name, province_url))
                msg = f"[{ilan_turu}] İl taranırken hata: {prov_exc}"
                logger.exception("%s (%s - %s)", msg, province_name, province_url)
                log_error(msg, modul=f"scraper.{ilan_turu}.province", il=province_name, url=province_url)

        # Pass 2: Retry any failed provinces after a short cooldown
        if failed_provinces:
            cooldown = 30
            logger.info(
                "[%s] Hata alınan %d il %d sn beklendikten sonra tekrar denenecek: %s",
                ilan_turu,
                len(failed_provinces),
                cooldown,
                ", ".join(p[0] for p in failed_provinces),
            )
            time.sleep(cooldown)
            for idx, (province_name, province_url) in enumerate(failed_provinces, start=1):
                try:
                    if idx > 1:
                        polite_sleep(3.0, 6.0)
                    f_cnt, n_cnt, e_cnt = _process_province(province_name, province_url, ilan_turu=ilan_turu)
                    total_found += f_cnt
                    total_new += n_cnt
                    total_errors += e_cnt
                    logger.info("[%s] Tekrar deneme başarılı: %s (%d ilan)", ilan_turu, province_name, f_cnt)
                    if n_cnt > 0:
                        sent_count += _send_pending_notifications()
                except Exception as retry_exc:
                    total_errors += 1
                    msg = f"[{ilan_turu}] Tekrar denemede de hata: {retry_exc}"
                    logger.error("%s (%s - %s)", msg, province_name, province_url)
                    log_error(msg, modul=f"scraper.{ilan_turu}.province_retry", il=province_name, url=province_url)

    try:
        # 1) İşçi ilanları
        _scan_category("isci")
        # 2) Memur ilanları (bağımsız — işçi hatası memuru, memur hatası işçiyi durdurmaz)
        _scan_category("memur")
    finally:
        scraper.close()

    # Final pass for any previously unsent notifications (skip other cities when TARGET_CITIES is set)
    if notifier.is_configured():
        if os.getenv("TARGET_CITIES", "").strip():
            logger.info("TARGET_CITIES aktif olduğu için diğer illerin bekleyen bildirimleri gönderilmedi.")
        else:
            sent_count += _send_pending_notifications(limit=200)
    else:
        logger.warning("Telegram ayarları eksik; bildirim gönderimi atlandı.")

    # Auto-standardize any records not yet cleaned by Gemini
    if os.getenv("GEMINI_API_KEY", "").strip():
        try:
            from src.cleanup_db import run_cleanup
            run_cleanup(batch_size=25, dry_run=False)
        except Exception as exc:
            logger.warning("Otomatik Gemini temizleme sırasında hata: %s", exc)

    elapsed = (datetime.now(timezone.utc) - started_at).total_seconds()
    logger.info(
        "=== Döngü Tamamlandı | Süre: %.1f sn | Bulunan: %d | Yeni: %d | Mükerrer: %d | Gönderilen: %d | Başarısız Bildirim: %d | Hata: %d ===",
        elapsed,
        total_found,
        total_new,
        total_duplicates,
        sent_count,
        total_notify_failed,
        total_errors,
    )


def main() -> None:
    init_db()

    run_only_once = os.getenv("RUN_ONLY_ONCE", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    interval_minutes = int(os.getenv("CHECK_INTERVAL_MINUTES", "60"))

    # Start interactive Telegram command listener (/start, /iller, /il <sehir>) in normal mode
    cmd_listener = None
    if not run_only_once:
        cmd_listener = TelegramCommandListener()
        cmd_listener.start()

    # Run immediately on startup
    run_check_cycle()

    if run_only_once:
        logger.info("RUN_ONLY_ONCE=true olduğu için uygulama sonlandırılıyor.")
        return

    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(
        run_check_cycle,
        trigger="interval",
        minutes=interval_minutes,
        id="iskur_scrape_job",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    import signal

    def _handle_shutdown(signum, _frame):
        logger.info("Kapanma sinyali alındı (%s); servisler durduruluyor...", signum)
        if cmd_listener:
            cmd_listener.stop()
        if scheduler.running:
            scheduler.shutdown(wait=False)

    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    logger.info(
        "Zamanlayıcı başlatıldı. Her %d dakikada bir tarama yapılacak.",
        interval_minutes,
    )
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        if cmd_listener:
            cmd_listener.stop()
        logger.info("Zamanlayıcı durduruldu.")


if __name__ == "__main__":
    main()

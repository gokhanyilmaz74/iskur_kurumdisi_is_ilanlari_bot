import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Collection, Dict, List, Optional, Tuple

from apscheduler.schedulers.blocking import BlockingScheduler
from dotenv import load_dotenv
from sqlalchemy import select

load_dotenv()

from src.bot_commands import TelegramCommandListener  # noqa: E402
from src.cleanup_db import run_cleanup  # noqa: E402
from src.database import (  # noqa: E402
    Ilan,
    create_ilan,
    get_pending_notifications,
    get_session,
    ilan_exists,
    init_db,
    log_error,
    mark_telegram_sent,
)
from src.domain import compute_son_basvuru_date, slugify_city  # noqa: E402
from src.notifier import TelegramNotifier  # noqa: E402
from src.pdf_parser import extract_ilan_details, extract_memur_details  # noqa: E402
from src.scraper import (  # noqa: E402
    IskurScraper,
    LISTING_URL,
    MEMUR_LISTING_URL,
    WafBlockedError,
    polite_sleep,
)
from src.text_utils import redact_telegram_token  # noqa: E402

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("iskur_bot")

_shutdown_event: Optional[threading.Event] = None


def _snapshot_ilan(ilan: Ilan) -> SimpleNamespace:
    return SimpleNamespace(
        id=int(ilan.id),
        ilan_turu=getattr(ilan, "ilan_turu", "isci") or "isci",
        il=getattr(ilan, "il", None),
        ilce=getattr(ilan, "ilce", None),
        kurum_adi=getattr(ilan, "kurum_adi", None),
        baslik=getattr(ilan, "baslik", None),
        yayin_tarihi=getattr(ilan, "yayin_tarihi", None),
        son_basvuru_tarihi=getattr(ilan, "son_basvuru_tarihi", None),
        son_basvuru_date=getattr(ilan, "son_basvuru_date", None),
        meslek_adi=getattr(ilan, "meslek_adi", None),
        acik_is_sayisi=getattr(ilan, "acik_is_sayisi", None),
        basvuru_tarihleri=getattr(ilan, "basvuru_tarihleri", None),
        kpss_bilgisi=getattr(ilan, "kpss_bilgisi", None),
        pdf_url=getattr(ilan, "pdf_url", None),
        dosya_yolu=getattr(ilan, "dosya_yolu", None),
        telegram_gonderildi=bool(getattr(ilan, "telegram_gonderildi", False)),
    )


def _truncate(value: Optional[str], max_len: int) -> Optional[str]:
    if value is None:
        return None
    return value[:max_len]


def _parse_target_slugs() -> Optional[List[str]]:
    raw_targets = os.getenv("TARGET_CITIES", "").strip()
    if not raw_targets:
        return None
    return [
        slug
        for c in raw_targets.split(",")
        if c.strip() and (slug := slugify_city(c, max_len=40)) is not None
    ]


def send_pending_notifications(
    notifier: TelegramNotifier,
    limit: int = 200,
    il_slugs: Optional[Collection[str]] = None,
) -> Tuple[int, int]:
    """
    Send unsent announcements to Telegram outside open DB transactions.
    Returns (sent_count, failed_count).
    """
    if not notifier.is_configured():
        return 0, 0

    try:
        with get_session() as read_session:
            pending = get_pending_notifications(read_session, limit=limit, il_slugs=il_slugs)
            snapshots = [_snapshot_ilan(ilan) for ilan in pending]
    except Exception as db_exc:
        msg = f"Bekleyen Telegram bildirimleri okunamadı: {db_exc}"
        logger.exception(msg)
        log_error(msg, modul="main.notify.fetch")
        return 0, 1

    if snapshots:
        logger.info("Telegram bekleyen bildirim sayısı: %d", len(snapshots))

    sent = 0
    failed = 0
    for snap in snapshots:
        try:
            ok = notifier.send_ilan(snap)
            if ok:
                with get_session() as write_session:
                    mark_telegram_sent(write_session, snap.id)
                sent += 1
            else:
                failed += 1
                log_error(
                    f"Telegram bildirimi gönderilemedi (ilan_id={snap.id})",
                    modul=f"notifier.{snap.ilan_turu}",
                    il=snap.il,
                    url=snap.pdf_url,
                )
        except Exception as notify_exc:
            failed += 1
            msg = redact_telegram_token(
                f"Telegram bildirim gönderiminde hata (ilan_id={snap.id}): {notify_exc}"
            )
            logger.error("%s", msg)
            log_error(
                msg,
                modul=f"notifier.{snap.ilan_turu}",
                il=snap.il,
                url=snap.pdf_url,
            )

    return sent, failed


def process_province(
    scraper: IskurScraper,
    notifier: TelegramNotifier,
    province_name: str,
    province_url: str,
    ilan_turu: str = "isci",
    force_resend: bool = False,
    stop_event: Optional[threading.Event] = None,
) -> Tuple[int, int, int, int, int]:
    """
    Process a single province page.
    Returns (found, new_count, duplicates, errors, sent_count).
    Raises on province-level fetch/WAF errors.
    """
    active_stop = stop_event or _shutdown_event
    if active_stop is not None and active_stop.is_set():
        return 0, 0, 0, 0, 0

    if ilan_turu == "memur":
        items = scraper.parse_memur_province_page(province_name, province_url)
    else:
        items = scraper.parse_province_page(province_name, province_url)

    found = len(items)
    if not items:
        return 0, 0, 0, 0, 0

    all_hashes = [item["pdf_url_hash"] for item in items]
    with get_session() as session:
        existing_hashes = set(
            session.execute(
                select(Ilan.pdf_url_hash).where(Ilan.pdf_url_hash.in_(all_hashes))
            )
            .scalars()
            .all()
        )

    new_count = 0
    duplicates = 0
    errors = 0
    sent_count = 0

    for item in items:
        if active_stop is not None and active_stop.is_set():
            logger.info("Kapanma sinyali nedeniyle il taraması durduruldu (%s).", province_name)
            break
        pdf_hash = item["pdf_url_hash"]
        try:
            already_exists = pdf_hash in existing_hashes
            if already_exists and not force_resend:
                duplicates += 1
                continue

            if already_exists and force_resend:
                with get_session() as read_session:
                    existing = read_session.execute(
                        select(Ilan).where(Ilan.pdf_url_hash == pdf_hash).limit(1)
                    ).scalar_one_or_none()
                    existing_snap = _snapshot_ilan(existing) if existing else None

                if not existing_snap:
                    duplicates += 1
                    continue

                dosya_yolu = existing_snap.dosya_yolu
                if not dosya_yolu or not Path(dosya_yolu).exists():
                    try:
                        polite_sleep(1.0, 2.0)
                        dosya_yolu = scraper.download_pdf(item, referer=province_url)
                    except WafBlockedError:
                        raise
                    except Exception as dl_exc:
                        logger.warning(
                            "PDF tekrar indirilemedi (%s - %s): %s",
                            province_name,
                            item["pdf_url"],
                            dl_exc,
                        )
                        dosya_yolu = None

                details: Dict[str, Optional[str]] = {}
                if dosya_yolu:
                    details = (
                        extract_memur_details(dosya_yolu)
                        if ilan_turu == "memur"
                        else extract_ilan_details(dosya_yolu)
                    )

                with get_session() as write_session:
                    existing = write_session.get(Ilan, existing_snap.id)
                    if existing:
                        if dosya_yolu and dosya_yolu != existing.dosya_yolu:
                            existing.dosya_yolu = dosya_yolu
                        fields_updated = False
                        field_limits = {
                            "meslek_adi": 500,
                            "acik_is_sayisi": 50,
                            "basvuru_tarihleri": 120,
                        }
                        if ilan_turu == "memur":
                            field_limits["kpss_bilgisi"] = 200
                        for field_name, max_len in field_limits.items():
                            val = details.get(field_name)
                            if val is not None:
                                setattr(existing, field_name, _truncate(val, max_len))
                                fields_updated = True
                        if ilan_turu == "memur":
                            for text_field in ("egitim_sartlari", "ozel_sartlar"):
                                val = details.get(text_field)
                                if val is not None:
                                    setattr(existing, text_field, val)
                                    fields_updated = True

                        existing.son_basvuru_date = compute_son_basvuru_date(
                            existing.son_basvuru_tarihi,
                            existing.basvuru_tarihleri,
                        )
                        if fields_updated:
                            existing.gemini_temizlendi = False
                        write_session.flush()
                        send_snap = _snapshot_ilan(existing)
                    else:
                        send_snap = None

                if send_snap and notifier.is_configured():
                    if notifier.send_ilan(send_snap):
                        with get_session() as mark_session:
                            mark_telegram_sent(mark_session, send_snap.id)
                        sent_count += 1
                continue

            dosya_yolu = None
            try:
                polite_sleep(1.5, 3.5)
                dosya_yolu = scraper.download_pdf(item, referer=province_url)
            except WafBlockedError:
                raise
            except Exception as dl_exc:
                errors += 1
                msg = f"PDF indirilemedi: {dl_exc}"
                logger.error("%s (%s - %s)", msg, province_name, item["pdf_url"])
                log_error(
                    msg,
                    modul=f"scraper.{ilan_turu}.download_pdf",
                    il=province_name,
                    url=item["pdf_url"],
                )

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
                    existing_hashes.add(pdf_hash)
                    new_count += 1
                    logger.info(
                        "Yeni [%s] ilan kaydedildi: il=%s kurum=%s",
                        ilan_turu,
                        item["il"],
                        (item.get("kurum_adi") or "")[:60],
                    )
        except WafBlockedError:
            raise
        except Exception as item_exc:
            errors += 1
            msg = f"İlan işlenirken hata: {item_exc}"
            logger.exception("%s (%s)", msg, province_name)
            log_error(
                msg,
                modul=f"main.{ilan_turu}.item",
                il=province_name,
                url=item.get("pdf_url"),
            )

    return found, new_count, duplicates, errors, sent_count


def _after_province_new_records(
    notifier: TelegramNotifier,
    province_name: str,
    ilan_turu: str,
    target_slugs: Optional[List[str]],
) -> Tuple[int, int]:
    """Optionally clean newly inserted province records with Gemini, then dispatch notifications."""
    if os.getenv("GEMINI_API_KEY", "").strip():
        prov_slug = slugify_city(province_name, max_len=40)
        try:
            run_cleanup(batch_size=25, dry_run=False, only_il_slug=prov_slug)
        except Exception as cleanup_exc:
            logger.warning(
                "[%s] İl bazlı Gemini temizleme sırasında hata (%s): %s",
                ilan_turu,
                province_name,
                cleanup_exc,
            )
    return send_pending_notifications(notifier, il_slugs=target_slugs)


def scan_category(
    scraper: IskurScraper,
    notifier: TelegramNotifier,
    ilan_turu: str,
    target_slugs: Optional[List[str]] = None,
    force_resend: bool = False,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, int]:
    """Scan all active provinces for a single category (`isci` or `memur`)."""
    active_stop = stop_event or _shutdown_event
    stats = {
        "found": 0,
        "new": 0,
        "duplicates": 0,
        "errors": 0,
        "sent": 0,
        "notify_failed": 0,
    }
    listing_url = MEMUR_LISTING_URL if ilan_turu == "memur" else LISTING_URL
    failed_provinces: List[Tuple[str, str]] = []

    if active_stop is not None and active_stop.is_set():
        return stats

    try:
        provinces = (
            scraper.fetch_memur_province_links()
            if ilan_turu == "memur"
            else scraper.fetch_province_links()
        )
    except Exception as exc:
        stats["errors"] += 1
        msg = f"[{ilan_turu}] Ana sayfadan il listesi alınamadı: {exc}"
        logger.exception(msg)
        log_error(msg, modul=f"scraper.{ilan_turu}.fetch_province_links", url=listing_url)
        return stats

    for idx, (province_name, province_url) in enumerate(provinces, start=1):
        if active_stop is not None and active_stop.is_set():
            logger.info("[%s] Kapanma sinyali nedeniyle kategori taraması durduruldu.", ilan_turu)
            return stats
        try:
            if idx > 1:
                polite_sleep(2.0, 5.0)
            if active_stop is not None and active_stop.is_set():
                return stats
            pp_kwargs: Dict[str, object] = {
                "ilan_turu": ilan_turu,
                "force_resend": force_resend,
            }
            if stop_event is not None:
                pp_kwargs["stop_event"] = stop_event
            f_cnt, n_cnt, d_cnt, e_cnt, s_cnt = process_province(
                scraper,
                notifier,
                province_name,
                province_url,
                **pp_kwargs,
            )
            stats["found"] += f_cnt
            stats["new"] += n_cnt
            stats["duplicates"] += d_cnt
            stats["errors"] += e_cnt
            stats["sent"] += s_cnt
            if n_cnt > 0:
                if active_stop is not None and active_stop.is_set():
                    return stats
                sent_now, failed_now = _after_province_new_records(
                    notifier, province_name, ilan_turu, target_slugs
                )
                stats["sent"] += sent_now
                stats["notify_failed"] += failed_now
        except WafBlockedError as waf_exc:
            stats["errors"] += 1
            failed_provinces.append((province_name, province_url))
            msg = f"[{ilan_turu}] {waf_exc} — Sıradaki ile geçiliyor, döngü sonunda tekrar denenecek."
            logger.warning(msg)
            log_error(
                msg,
                seviye="WARNING",
                modul=f"scraper.{ilan_turu}.waf",
                il=province_name,
                url=province_url,
            )
        except Exception as prov_exc:
            stats["errors"] += 1
            failed_provinces.append((province_name, province_url))
            msg = f"[{ilan_turu}] İl taranırken hata: {prov_exc}"
            logger.exception("%s (%s - %s)", msg, province_name, province_url)
            log_error(
                msg,
                modul=f"scraper.{ilan_turu}.province",
                il=province_name,
                url=province_url,
            )

    if failed_provinces:
        if active_stop is not None and active_stop.is_set():
            return stats
        cooldown = 30
        logger.info(
            "[%s] Hata alınan %d il %d sn beklendikten sonra tekrar denenecek: %s",
            ilan_turu,
            len(failed_provinces),
            cooldown,
            ", ".join(p[0] for p in failed_provinces),
        )
        if active_stop is not None:
            if active_stop.wait(cooldown):
                return stats
        else:
            time.sleep(cooldown)
        for idx, (province_name, province_url) in enumerate(failed_provinces, start=1):
            if active_stop is not None and active_stop.is_set():
                return stats
            try:
                if idx > 1:
                    polite_sleep(3.0, 6.0)
                if active_stop is not None and active_stop.is_set():
                    return stats
                pp_retry_kwargs: Dict[str, object] = {
                    "ilan_turu": ilan_turu,
                    "force_resend": force_resend,
                }
                if stop_event is not None:
                    pp_retry_kwargs["stop_event"] = stop_event
                f_cnt, n_cnt, d_cnt, e_cnt, s_cnt = process_province(
                    scraper,
                    notifier,
                    province_name,
                    province_url,
                    **pp_retry_kwargs,
                )
                stats["found"] += f_cnt
                stats["new"] += n_cnt
                stats["duplicates"] += d_cnt
                stats["errors"] += e_cnt
                stats["sent"] += s_cnt
                logger.info("[%s] Tekrar deneme başarılı: %s (%d ilan)", ilan_turu, province_name, f_cnt)
                if n_cnt > 0:
                    if active_stop is not None and active_stop.is_set():
                        return stats
                    sent_now, failed_now = _after_province_new_records(
                        notifier, province_name, ilan_turu, target_slugs
                    )
                    stats["sent"] += sent_now
                    stats["notify_failed"] += failed_now
            except Exception as retry_exc:
                stats["errors"] += 1
                msg = f"[{ilan_turu}] Tekrar denemede de hata: {retry_exc}"
                logger.error("%s (%s - %s)", msg, province_name, province_url)
                log_error(
                    msg,
                    modul=f"scraper.{ilan_turu}.province_retry",
                    il=province_name,
                    url=province_url,
                )

    return stats


def run_check_cycle(
    scraper: Optional[IskurScraper] = None,
    notifier: Optional[TelegramNotifier] = None,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, int]:
    """Run one full scrape, save, download, Gemini cleanup, and Telegram notification cycle."""
    started_at = datetime.now(timezone.utc)
    logger.info("=== İŞKUR Tarama Döngüsü Başladı ===")

    active_stop = stop_event or _shutdown_event
    active_scraper = scraper or IskurScraper()
    active_notifier = notifier or TelegramNotifier()

    total_found = 0
    total_new = 0
    total_duplicates = 0
    total_errors = 0
    total_notify_failed = 0
    sent_count = 0

    force_resend = os.getenv("FORCE_RESEND", "false").strip().lower() in ("1", "true", "yes")
    if force_resend:
        logger.info("FORCE_RESEND=true aktif: mevcut kayıtlar da Telegram'a yeniden gönderilecek.")

    target_slugs = _parse_target_slugs()

    try:
        for category in ("isci", "memur"):
            if active_stop is not None and active_stop.is_set():
                logger.info("Kapanma sinyali alındı; kalan kategori taraması atlandı.")
                break
            scan_kwargs: Dict[str, object] = {
                "target_slugs": target_slugs,
                "force_resend": force_resend,
            }
            if stop_event is not None:
                scan_kwargs["stop_event"] = stop_event
            cat_stats = scan_category(
                active_scraper,
                active_notifier,
                category,
                **scan_kwargs,
            )
            total_found += cat_stats["found"]
            total_new += cat_stats["new"]
            total_duplicates += cat_stats["duplicates"]
            total_errors += cat_stats["errors"]
            sent_count += cat_stats["sent"]
            total_notify_failed += cat_stats["notify_failed"]

        # Auto-standardize any remaining uncleaned records BEFORE sending end-of-cycle queue
        if (active_stop is None or not active_stop.is_set()) and os.getenv("GEMINI_API_KEY", "").strip():
            try:
                if target_slugs is None:
                    run_cleanup(batch_size=25, dry_run=False)
                else:
                    for slug in target_slugs:
                        if active_stop is not None and active_stop.is_set():
                            break
                        run_cleanup(batch_size=25, dry_run=False, only_il_slug=slug)
            except Exception as exc:
                logger.warning("Otomatik Gemini temizleme sırasında hata: %s", exc)

        if active_stop is None or not active_stop.is_set():
            if active_notifier.is_configured():
                if target_slugs is not None:
                    logger.info(
                        "TARGET_CITIES aktif; bekleyen bildirimler yalnızca hedef iller için kontrol ediliyor."
                    )
                sent_now, failed_now = send_pending_notifications(
                    active_notifier, limit=200, il_slugs=target_slugs
                )
                sent_count += sent_now
                total_notify_failed += failed_now
            else:
                logger.warning("Telegram ayarları eksik; bildirim gönderimi atlandı.")
    finally:
        if hasattr(active_scraper, "close"):
            active_scraper.close()
        if hasattr(active_notifier, "close"):
            active_notifier.close()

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
    return {
        "found": total_found,
        "new": total_new,
        "duplicates": total_duplicates,
        "sent": sent_count,
        "notify_failed": total_notify_failed,
        "errors": total_errors,
    }


def main() -> None:
    global _shutdown_event
    init_db()

    run_only_once = os.getenv("RUN_ONLY_ONCE", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    raw_interval = os.getenv("CHECK_INTERVAL_MINUTES", "60").strip()
    try:
        interval_minutes = int(raw_interval)
    except ValueError as exc:
        raise ValueError(f"CHECK_INTERVAL_MINUTES geçersiz tamsayı: {raw_interval!r}") from exc
    if interval_minutes < 1:
        raise ValueError(
            f"CHECK_INTERVAL_MINUTES en az 1 olmalıdır (alınan: {interval_minutes})."
        )

    stop_event = threading.Event()
    _shutdown_event = stop_event
    scheduler = BlockingScheduler(timezone="UTC")
    cmd_listener: Optional[TelegramCommandListener] = None
    watcher_thread: Optional[threading.Thread] = None

    def _handle_shutdown(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    try:
        # Start interactive Telegram command listener (/start, /iller, /il <sehir>) in normal mode
        if not run_only_once:
            cmd_listener = TelegramCommandListener()
            cmd_listener.start()

        # Run immediately on startup (respecting shutdown signals received during startup)
        if not stop_event.is_set():
            run_check_cycle()

        if run_only_once or stop_event.is_set():
            logger.info(
                "RUN_ONLY_ONCE=true veya kapanma sinyali nedeniyle uygulama sonlandırılıyor."
            )
            return

        scheduler.add_job(
            run_check_cycle,
            trigger="interval",
            minutes=interval_minutes,
            id="iskur_scrape_job",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )

        logger.info(
            "Zamanlayıcı başlatıldı. Her %d dakikada bir tarama yapılacak.",
            interval_minutes,
        )

        def _shutdown_watcher() -> None:
            stop_event.wait()
            logger.info("Kapanma sinyali alındı; zamanlayıcı durduruluyor...")
            if getattr(scheduler, "running", False):
                scheduler.shutdown(wait=False)

        watcher_thread = threading.Thread(
            target=_shutdown_watcher,
            name="shutdown-watcher",
            daemon=True,
        )
        watcher_thread.start()

        try:
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            logger.info("Zamanlayıcı durduruldu.")
    finally:
        stop_event.set()
        if watcher_thread is not None:
            watcher_thread.join(timeout=2.0)
        if cmd_listener:
            cmd_listener.stop()
        _shutdown_event = None


if __name__ == "__main__":
    main()

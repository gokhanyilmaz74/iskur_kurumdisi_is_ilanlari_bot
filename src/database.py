import logging
import os
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import Collection, Generator, List, Optional, Union

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    event,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Engine, URL
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from src.domain import (
    compute_son_basvuru_date,
    compute_url_hash,
    slugify_city,
    slugify_tr,
)
from src.text_utils import redact_telegram_token

logger = logging.getLogger(__name__)

_PG_INIT_DB_LOCK_ID = 74829104

__all__ = [
    "Base",
    "Ilan",
    "Log",
    "SessionLocal",
    "compute_son_basvuru_date",
    "compute_url_hash",
    "configure_database",
    "create_ilan",
    "get_database_url",
    "get_engine",
    "get_pending_notifications",
    "get_session",
    "get_session_factory",
    "ilan_exists",
    "init_db",
    "log_error",
    "mark_telegram_sent",
    "reset_engine",
    "slugify_city",
    "slugify_tr",
]


class Base(DeclarativeBase):
    pass


class Ilan(Base):
    __tablename__ = "ilanlar"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ilan_turu: Mapped[str] = mapped_column(
        String(20), nullable=False, default="isci", server_default="isci", index=True
    )
    il: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    il_slug: Mapped[Optional[str]] = mapped_column(String(40), nullable=True, index=True)
    ilce: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    kurum_adi: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    baslik: Mapped[str] = mapped_column(Text, nullable=False)
    yayin_tarihi: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    son_basvuru_tarihi: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    son_basvuru_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    meslek_adi: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    acik_is_sayisi: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    basvuru_tarihleri: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    kpss_bilgisi: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    egitim_sartlari: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ozel_sartlar: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pdf_url: Mapped[str] = mapped_column(Text, nullable=False)
    pdf_url_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    dosya_yolu: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    telegram_gonderildi: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false", index=True
    )
    gemini_temizlendi: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false", index=True
    )
    olusturulma_zamani: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        Index("ix_ilanlar_pdf_url_hash", "pdf_url_hash", unique=True),
    )

    def __repr__(self) -> str:
        return f"<Ilan id={self.id} il={self.il!r} kurum={self.kurum_adi!r} sent={self.telegram_gonderildi}>"


@event.listens_for(Ilan, "before_insert")
def _sync_ilan_before_insert(_mapper, _connection, target: Ilan) -> None:
    target.il_slug = slugify_city(target.il, max_len=40) if target.il else None
    computed = compute_son_basvuru_date(
        target.son_basvuru_tarihi,
        target.basvuru_tarihleri,
    )
    if computed is not None:
        target.son_basvuru_date = computed


@event.listens_for(Ilan, "before_update")
def _sync_ilan_before_update(_mapper, _connection, target: Ilan) -> None:
    target.il_slug = slugify_city(target.il, max_len=40) if target.il else None
    computed = compute_son_basvuru_date(
        target.son_basvuru_tarihi,
        target.basvuru_tarihleri,
    )
    if computed is not None:
        target.son_basvuru_date = computed
        return

    try:
        state = inspect(target)
        date_changed = state.attrs.son_basvuru_date.history.has_changes()
        text_changed = (
            state.attrs.son_basvuru_tarihi.history.has_changes()
            or state.attrs.basvuru_tarihleri.history.has_changes()
        )
        if text_changed and not date_changed:
            target.son_basvuru_date = None
    except Exception:
        pass


class Log(Base):
    __tablename__ = "log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    seviye: Mapped[str] = mapped_column(String(20), nullable=False, default="ERROR", index=True)
    modul: Mapped[str] = mapped_column(String(100), nullable=False, default="iskur_bot")
    il: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    hata_mesaji: Mapped[str] = mapped_column(Text, nullable=False)
    olusturulma_zamani: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )

    def __repr__(self) -> str:
        return f"<Log id={self.id} seviye={self.seviye!r} il={self.il!r}>"


_engine: Optional[Engine] = None
_session_factory: Optional[sessionmaker] = None
_custom_db_url: Optional[Union[str, URL]] = None


def get_database_url() -> Union[str, URL]:
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return database_url
    user = os.getenv("POSTGRES_USER", "iskur_user")
    password = os.getenv("POSTGRES_PASSWORD", "")
    db = os.getenv("POSTGRES_DB", "iskur_db")
    host = os.getenv("POSTGRES_HOST", "db")
    port_raw = os.getenv("POSTGRES_PORT", "5432")
    try:
        port = int(port_raw)
    except (TypeError, ValueError):
        port = 5432
    return URL.create(
        "postgresql+psycopg2",
        username=user,
        password=password,
        host=host,
        port=port,
        database=db,
    )


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        url = _custom_db_url if _custom_db_url is not None else get_database_url()
        is_sqlite = (
            url.drivername.startswith("sqlite")
            if isinstance(url, URL)
            else str(url).startswith("sqlite")
        )
        engine_kwargs: dict = {
            "pool_pre_ping": True,
            "future": True,
        }
        if not is_sqlite:
            engine_kwargs["pool_size"] = 5
            engine_kwargs["max_overflow"] = 10
        _engine = create_engine(url, **engine_kwargs)
    return _engine


def get_session_factory() -> sessionmaker:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(
            bind=get_engine(),
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
    return _session_factory


def SessionLocal() -> Session:
    """Create and return a new SQLAlchemy Session lazily."""
    return get_session_factory()()


def configure_database(url: Union[str, URL]) -> None:
    """Configure a custom database URL (primarily for isolated tests) and reset engine state."""
    global _custom_db_url
    reset_engine()
    _custom_db_url = url


def reset_engine() -> None:
    """Dispose the cached engine and clear lazy database singletons."""
    global _engine, _session_factory, _custom_db_url
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
    _custom_db_url = None


def __getattr__(name: str):
    if name == "engine":
        return get_engine()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def log_error(
    hata_mesaji: str,
    *,
    seviye: str = "ERROR",
    modul: str = "iskur_bot",
    il: Optional[str] = None,
    url: Optional[str] = None,
) -> None:
    """Safely persist an error/warning entry into the PostgreSQL `log` table."""
    safe_msg = redact_telegram_token(hata_mesaji)
    safe_url = redact_telegram_token(url) if url is not None else None
    try:
        with get_session() as session:
            entry = Log(
                seviye=seviye[:20],
                modul=modul[:100],
                il=il[:100] if il else None,
                url=safe_url,
                hata_mesaji=safe_msg,
            )
            session.add(entry)
    except Exception as db_exc:
        logger.warning(
            "Hata DB `log` tablosuna yazılamadı: %s",
            redact_telegram_token(str(db_exc)),
        )


def init_db() -> None:
    """Create database tables if they do not exist and ensure new columns/backfills exist."""
    logger.info("Veritabanı tabloları kontrol ediliyor / oluşturuluyor...")
    eng = get_engine()
    with eng.begin() as conn:
        if eng.dialect.name == "postgresql":
            conn.execute(text(f"SELECT pg_advisory_xact_lock({_PG_INIT_DB_LOCK_ID})"))

        Base.metadata.create_all(bind=conn)

        if eng.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS meslek_adi VARCHAR(500);"))
            conn.execute(text("ALTER TABLE ilanlar ALTER COLUMN meslek_adi TYPE VARCHAR(500);"))
            conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS acik_is_sayisi VARCHAR(50);"))
            conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS basvuru_tarihleri VARCHAR(120);"))
            conn.execute(
                text(
                    "ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS gemini_temizlendi BOOLEAN NOT NULL DEFAULT FALSE;"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS ilan_turu VARCHAR(20) NOT NULL DEFAULT 'isci';"
                )
            )
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_ilanlar_ilan_turu ON ilanlar (ilan_turu);")
            )
            conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS kpss_bilgisi VARCHAR(200);"))
            conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS egitim_sartlari TEXT;"))
            conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS ozel_sartlar TEXT;"))
            conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS son_basvuru_date DATE;"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_ilanlar_son_basvuru_date ON ilanlar (son_basvuru_date);"
                )
            )
            conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS il_slug VARCHAR(40);"))
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_ilanlar_il_slug ON ilanlar (il_slug);")
            )

        # Backfill derived columns for existing rows within the same transaction
        rows = conn.execute(
            select(
                Ilan.id,
                Ilan.il,
                Ilan.il_slug,
                Ilan.son_basvuru_tarihi,
                Ilan.basvuru_tarihleri,
                Ilan.son_basvuru_date,
            ).where(
                (Ilan.il_slug.is_(None))
                | (
                    Ilan.son_basvuru_date.is_(None)
                    & (
                        Ilan.son_basvuru_tarihi.is_not(None)
                        | Ilan.basvuru_tarihleri.is_not(None)
                    )
                )
            )
        ).all()

        for row in rows:
            updates: dict = {}
            if row.il_slug is None and row.il:
                slug = slugify_city(row.il, max_len=40)
                if slug is not None:
                    updates["il_slug"] = slug
            if row.son_basvuru_date is None:
                computed = compute_son_basvuru_date(
                    row.son_basvuru_tarihi,
                    row.basvuru_tarihleri,
                )
                if computed is not None:
                    updates["son_basvuru_date"] = computed
            if updates:
                conn.execute(
                    Ilan.__table__.update()
                    .where(Ilan.__table__.c.id == row.id)
                    .values(**updates)
                )

    logger.info("Veritabanı tabloları hazır.")


@contextmanager
def get_session() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def ilan_exists(session: Session, pdf_url_hash: str) -> bool:
    """Check if an announcement already exists by its pdf_url_hash."""
    stmt = select(Ilan.id).where(Ilan.pdf_url_hash == pdf_url_hash).limit(1)
    return session.execute(stmt).first() is not None


def _truncate(value: Optional[str], max_len: int) -> Optional[str]:
    if value is None:
        return None
    return value[:max_len]


def create_ilan(session: Session, data: dict) -> Ilan:
    """Insert a new Ilan record into the database with bounded field truncation."""
    il_raw = data["il"]
    son_basvuru_tarihi = _truncate(data.get("son_basvuru_tarihi"), 50)
    basvuru_tarihleri = _truncate(data.get("basvuru_tarihleri"), 120)
    computed_deadline = compute_son_basvuru_date(son_basvuru_tarihi, basvuru_tarihleri)

    ilan = Ilan(
        ilan_turu=_truncate(data.get("ilan_turu") or "isci", 20) or "isci",
        il=_truncate(il_raw, 100) or "",
        il_slug=slugify_city(il_raw, max_len=40),
        ilce=_truncate(data.get("ilce"), 100),
        kurum_adi=_truncate(data.get("kurum_adi"), 500),
        baslik=data["baslik"],
        yayin_tarihi=_truncate(data.get("yayin_tarihi"), 50),
        son_basvuru_tarihi=son_basvuru_tarihi,
        son_basvuru_date=computed_deadline or data.get("son_basvuru_date"),
        meslek_adi=_truncate(data.get("meslek_adi"), 500),
        acik_is_sayisi=_truncate(data.get("acik_is_sayisi"), 50),
        basvuru_tarihleri=basvuru_tarihleri,
        kpss_bilgisi=_truncate(data.get("kpss_bilgisi"), 200),
        egitim_sartlari=data.get("egitim_sartlari"),
        ozel_sartlar=data.get("ozel_sartlar"),
        pdf_url=data["pdf_url"],
        pdf_url_hash=_truncate(data["pdf_url_hash"], 64) or "",
        dosya_yolu=data.get("dosya_yolu"),
        telegram_gonderildi=False,
    )
    session.add(ilan)
    session.flush()
    return ilan


def get_pending_notifications(
    session: Session,
    limit: int = 100,
    il_slugs: Optional[Collection[str]] = None,
) -> List[Ilan]:
    """Return announcements that have not yet been sent to Telegram."""
    stmt = select(Ilan).where(Ilan.telegram_gonderildi.is_(False))
    if il_slugs is not None:
        slug_list = [s for s in il_slugs if s]
        if not slug_list:
            return []
        stmt = stmt.where(Ilan.il_slug.in_(slug_list))
    stmt = stmt.order_by(Ilan.id.asc()).limit(limit)
    return list(session.execute(stmt).scalars().all())


def mark_telegram_sent(session: Session, ilan_id: int) -> None:
    """Mark an announcement as sent to Telegram."""
    ilan = session.get(Ilan, ilan_id)
    if ilan:
        ilan.telegram_gonderildi = True
        session.flush()

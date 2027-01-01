import hashlib
import logging
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Generator, List, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


class Ilan(Base):
    __tablename__ = "ilanlar"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ilan_turu: Mapped[str] = mapped_column(
        String(20), nullable=False, default="isci", server_default="isci", index=True
    )
    il: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    ilce: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    kurum_adi: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    baslik: Mapped[str] = mapped_column(Text, nullable=False)
    yayin_tarihi: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    son_basvuru_tarihi: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    meslek_adi: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    acik_is_sayisi: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    basvuru_tarihleri: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    kpss_bilgisi: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    egitim_sartlari: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ozel_sartlar: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pdf_url: Mapped[str] = mapped_column(Text, nullable=False)
    pdf_url_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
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


def log_error(
    hata_mesaji: str,
    *,
    seviye: str = "ERROR",
    modul: str = "iskur_bot",
    il: Optional[str] = None,
    url: Optional[str] = None,
) -> None:
    """Safely persist an error/warning entry into the PostgreSQL `log` table."""
    try:
        with get_session() as session:
            entry = Log(
                seviye=seviye[:20],
                modul=modul[:100],
                il=il[:100] if il else None,
                url=url,
                hata_mesaji=hata_mesaji,
            )
            session.add(entry)
    except Exception as db_exc:
        logger.warning("Hata DB `log` tablosuna yazılamadı: %s", db_exc)


def compute_url_hash(url: str) -> str:
    """Return SHA-256 hex digest of a normalized URL."""
    normalized = url.strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def get_database_url() -> str:
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return database_url
    user = os.getenv("POSTGRES_USER", "iskur_user")
    password = os.getenv("POSTGRES_PASSWORD", "iskur_pass")
    db = os.getenv("POSTGRES_DB", "iskur_db")
    host = os.getenv("POSTGRES_HOST", "db")
    port = os.getenv("POSTGRES_PORT", "5432")
    return f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{db}"


engine = create_engine(
    get_database_url(),
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=10,
    future=True,
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def init_db() -> None:
    """Create database tables if they do not exist and ensure new columns exist."""
    logger.info("Veritabanı tabloları kontrol ediliyor / oluşturuluyor...")
    Base.metadata.create_all(bind=engine)
    # Lightweight migration for existing databases
    with engine.begin() as conn:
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
            text(
                "CREATE INDEX IF NOT EXISTS ix_ilanlar_ilan_turu ON ilanlar (ilan_turu);"
            )
        )
        conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS kpss_bilgisi VARCHAR(200);"))
        conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS egitim_sartlari TEXT;"))
        conn.execute(text("ALTER TABLE ilanlar ADD COLUMN IF NOT EXISTS ozel_sartlar TEXT;"))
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


def create_ilan(session: Session, data: dict) -> Ilan:
    """Insert a new Ilan record into the database."""
    ilan = Ilan(
        ilan_turu=data.get("ilan_turu", "isci"),
        il=data["il"],
        ilce=data.get("ilce"),
        kurum_adi=data.get("kurum_adi"),
        baslik=data["baslik"],
        yayin_tarihi=data.get("yayin_tarihi"),
        son_basvuru_tarihi=data.get("son_basvuru_tarihi"),
        meslek_adi=data.get("meslek_adi"),
        acik_is_sayisi=data.get("acik_is_sayisi"),
        basvuru_tarihleri=data.get("basvuru_tarihleri"),
        kpss_bilgisi=data.get("kpss_bilgisi"),
        egitim_sartlari=data.get("egitim_sartlari"),
        ozel_sartlar=data.get("ozel_sartlar"),
        pdf_url=data["pdf_url"],
        pdf_url_hash=data["pdf_url_hash"],
        dosya_yolu=data.get("dosya_yolu"),
        telegram_gonderildi=False,
    )
    session.add(ilan)
    session.flush()
    return ilan


def get_pending_notifications(session: Session, limit: int = 100) -> List[Ilan]:
    """Return announcements that have not yet been sent to Telegram."""
    stmt = (
        select(Ilan)
        .where(Ilan.telegram_gonderildi.is_(False))
        .order_by(Ilan.id.asc())
        .limit(limit)
    )
    return list(session.execute(stmt).scalars().all())


def mark_telegram_sent(session: Session, ilan_id: int) -> None:
    """Mark an announcement as sent to Telegram."""
    ilan = session.get(Ilan, ilan_id)
    if ilan:
        ilan.telegram_gonderildi = True
        session.flush()

import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from typing import List, Literal, Optional

from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import case, func, or_, select, text
from sqlalchemy.orm import Session

from src.database import Ilan, Log, SessionLocal, init_db
from src.domain import slugify_city, today_tr

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    skip_init = os.getenv("SKIP_INIT_DB", "").strip().lower() in ("1", "true", "yes")
    if not skip_init:
        init_db()
    yield


app = FastAPI(
    title="İŞKUR Kurumdışı Kamu İşçi Alım İlanları API",
    version="1.0.0",
    description="Saatlik tarama ile PostgreSQL'e kaydedilen İŞKUR ilanlarını sunan REST API.",
    lifespan=lifespan,
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    req_path = getattr(getattr(request, "url", None), "path", "")
    if req_path.rstrip("/") == "/loglar":
        response.headers["Cache-Control"] = "no-store"
    return response


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class IlanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    ilan_turu: str = "isci"
    il: str
    ilce: Optional[str] = None
    kurum_adi: Optional[str] = None
    baslik: str
    yayin_tarihi: Optional[str] = None
    son_basvuru_tarihi: Optional[str] = None
    meslek_adi: Optional[str] = None
    acik_is_sayisi: Optional[str] = None
    basvuru_tarihleri: Optional[str] = None
    kpss_bilgisi: Optional[str] = None
    egitim_sartlari: Optional[str] = None
    ozel_sartlar: Optional[str] = None
    pdf_url: str
    telegram_gonderildi: bool
    olusturulma_zamani: datetime


class IlOzet(BaseModel):
    il: str
    ilan_sayisi: int


class LogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    seviye: str
    modul: str
    il: Optional[str] = None
    url: Optional[str] = None
    hata_mesaji: str
    olusturulma_zamani: datetime


@app.get("/health", tags=["Sistem"])
def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("Veritabanı sağlık kontrolü başarısız: %s", exc)
        raise HTTPException(status_code=503, detail="Veritabanı bağlantısı kurulamadı")
    return {"status": "ok"}


@app.get("/istatistikler", tags=["Sistem"])
def get_istatistikler(db: Session = Depends(get_db)):
    today = today_tr()
    active_cond = or_(Ilan.son_basvuru_date.is_(None), Ilan.son_basvuru_date >= today)
    stmt = select(
        Ilan.ilan_turu,
        func.count(Ilan.id),
        func.coalesce(func.sum(case((active_cond, 1), else_=0)), 0),
    ).group_by(Ilan.ilan_turu)
    rows = db.execute(stmt).all()

    stats = {
        "toplam": 0,
        "aktif_toplam": 0,
        "isci": {"toplam": 0, "aktif": 0},
        "memur": {"toplam": 0, "aktif": 0},
    }
    for ilan_turu_val, toplam_cnt, aktif_cnt in rows:
        t_cnt = int(toplam_cnt or 0)
        a_cnt = int(aktif_cnt or 0)
        stats["toplam"] += t_cnt
        stats["aktif_toplam"] += a_cnt
        bucket = "memur" if ilan_turu_val == "memur" else "isci"
        stats[bucket]["toplam"] += t_cnt
        stats[bucket]["aktif"] += a_cnt
    return stats


@app.get("/iller", response_model=List[IlOzet], tags=["İlanlar"])
def list_iller(
    ilan_turu: Optional[Literal["isci", "memur"]] = Query(
        None, description="İlan türü filtresi: isci veya memur"
    ),
    aktif_sadece: bool = Query(True, description="Sadece günü geçmemiş ilanları say"),
    db: Session = Depends(get_db),
):
    stmt = (
        select(Ilan.il, func.count(Ilan.id))
        .group_by(Ilan.il)
        .order_by(Ilan.il.asc())
    )
    if ilan_turu:
        stmt = stmt.where(Ilan.ilan_turu == ilan_turu)
    if aktif_sadece:
        today = today_tr()
        stmt = stmt.where(
            or_(Ilan.son_basvuru_date.is_(None), Ilan.son_basvuru_date >= today)
        )
    rows = db.execute(stmt).all()
    return [IlOzet(il=il_name, ilan_sayisi=int(cnt)) for il_name, cnt in rows]


@app.get("/ilanlar", response_model=List[IlanOut], tags=["İlanlar"])
def list_ilanlar(
    il: Optional[str] = Query(None, description="İl adı filtresi (ör. adana, bartın)"),
    ilan_turu: Optional[Literal["isci", "memur"]] = Query(
        None, description="İlan türü filtresi: isci veya memur"
    ),
    aktif_sadece: bool = Query(True, description="Sadece günü geçmemiş ilanları getir"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = select(Ilan).order_by(Ilan.id.desc())
    if ilan_turu:
        stmt = stmt.where(Ilan.ilan_turu == ilan_turu)
    if aktif_sadece:
        today = today_tr()
        stmt = stmt.where(
            or_(Ilan.son_basvuru_date.is_(None), Ilan.son_basvuru_date >= today)
        )
    if il:
        target_slug = slugify_city(il, max_len=40)
        if target_slug is None:
            return []
        stmt = stmt.where(Ilan.il_slug == target_slug)
    stmt = stmt.offset(offset).limit(limit)
    return list(db.execute(stmt).scalars().all())


@app.get("/ilanlar/{ilan_id}", response_model=IlanOut, tags=["İlanlar"])
def get_ilan(
    ilan_id: int = Path(..., ge=1, le=2147483647),
    db: Session = Depends(get_db),
):
    ilan = db.get(Ilan, ilan_id)
    if not ilan:
        raise HTTPException(status_code=404, detail="İlan bulunamadı")
    return ilan


@app.get("/loglar", response_model=List[LogOut], tags=["Sistem"])
def list_loglar(
    limit: int = Query(50, ge=1, le=200),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    db: Session = Depends(get_db),
):
    admin_key = os.getenv("ADMIN_API_KEY", "").strip()
    if (
        not admin_key
        or not x_api_key
        or not secrets.compare_digest(x_api_key.encode("utf-8"), admin_key.encode("utf-8"))
    ):
        raise HTTPException(status_code=403, detail="Bu uç noktaya erişim yetkiniz yok")
    stmt = select(Log).order_by(Log.id.desc()).limit(limit)
    return list(db.execute(stmt).scalars().all())

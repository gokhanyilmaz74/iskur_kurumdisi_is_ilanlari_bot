import os
import secrets
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from src.bot_commands import _is_active
from src.database import Ilan, Log, SessionLocal, init_db
from src.scraper import slugify_tr


@asynccontextmanager
async def lifespan(_app: FastAPI):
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
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/istatistikler", tags=["Sistem"])
def get_istatistikler(db: Session = Depends(get_db)):
    today = date.today()
    rows = list(db.execute(select(Ilan)).scalars().all())
    isci_all = [r for r in rows if (r.ilan_turu or "isci") == "isci"]
    memur_all = [r for r in rows if r.ilan_turu == "memur"]
    return {
        "toplam": len(rows),
        "aktif_toplam": sum(1 for r in rows if _is_active(r, today)),
        "isci": {
            "toplam": len(isci_all),
            "aktif": sum(1 for r in isci_all if _is_active(r, today)),
        },
        "memur": {
            "toplam": len(memur_all),
            "aktif": sum(1 for r in memur_all if _is_active(r, today)),
        },
    }


@app.get("/iller", response_model=List[IlOzet], tags=["İlanlar"])
def list_iller(
    ilan_turu: Optional[str] = Query(None, description="İlan türü filtresi: isci veya memur"),
    aktif_sadece: bool = Query(True, description="Sadece günü geçmemiş ilanları say"),
    db: Session = Depends(get_db),
):
    today = date.today()
    stmt = select(Ilan)
    if ilan_turu:
        stmt = stmt.where(Ilan.ilan_turu == ilan_turu.strip().lower())
    rows = list(db.execute(stmt).scalars().all())
    if aktif_sadece:
        rows = [r for r in rows if _is_active(r, today)]
    counts = Counter(r.il for r in rows)
    return [
        IlOzet(il=il_name, ilan_sayisi=cnt)
        for il_name, cnt in sorted(counts.items(), key=lambda x: x[0])
    ]


@app.get("/ilanlar", response_model=List[IlanOut], tags=["İlanlar"])
def list_ilanlar(
    il: Optional[str] = Query(None, description="İl adı filtresi (ör. adana, bartın)"),
    ilan_turu: Optional[str] = Query(None, description="İlan türü filtresi: isci veya memur"),
    aktif_sadece: bool = Query(True, description="Sadece günü geçmemiş ilanları getir"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    today = date.today()
    stmt = select(Ilan).order_by(Ilan.id.desc())
    if ilan_turu:
        stmt = stmt.where(Ilan.ilan_turu == ilan_turu.strip().lower())
    rows = list(db.execute(stmt).scalars().all())

    if aktif_sadece:
        rows = [r for r in rows if _is_active(r, today)]
    if il:
        target_slug = slugify_tr(il, max_len=40)
        rows = [r for r in rows if slugify_tr(r.il, max_len=40) == target_slug]

    return rows[offset : offset + limit]


@app.get("/ilanlar/{ilan_id}", response_model=IlanOut, tags=["İlanlar"])
def get_ilan(ilan_id: int, db: Session = Depends(get_db)):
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
    if not admin_key or not x_api_key or not secrets.compare_digest(x_api_key, admin_key):
        raise HTTPException(status_code=403, detail="Bu uç noktaya erişim yetkiniz yok")
    stmt = select(Log).order_by(Log.id.desc()).limit(limit)
    return list(db.execute(stmt).scalars().all())

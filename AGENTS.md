# AGENTS.md — İŞKUR Kurumdışı Kamu İşçi Alım İlanları Botu

Bu dosya, yapay zeka asistanlarının projeyi her seferinde tüm kaynak kodları yeniden okumadan hızlı ve doğru şekilde anlaması için özet mimari ve kuralları içerir.

## 1. Proje Özeti
- **Amaç:** İŞKUR'daki aktif **Kurumdışı Kamu İşçi Alım İlanları** (`ilan_turu=isci`) ve **Kamu Memur Alım İlanları** (`ilan_turu=memur`) sayfalarını saatlik olarak tarayan, PDF'lerden meslek/kadro/sayı/tarih/KPSS bilgisi çıkaran, PostgreSQL'e kaydeden, FastAPI üzerinden sunan ve Telegram'a bildirim/komut yanıtı veren Python 3.11+ Docker Compose uygulaması.
- **Depo:** `https://github.com/gokhanyilmaz74/iskur_kurumdisi_is_ilanlari_bot.git` (`main` branch).
- **Sunucu:** Ubuntu, Docker Compose (`iskur_postgres`, `iskur_bot`, `iskur_api`).

## 2. Dosya Haritası
- `src/main.py` — `APScheduler` orkestrasyonu (başlangıçta + her `CHECK_INTERVAL_MINUTES` dakikada bir tarama). İl bazında anlık Telegram bildirimi gönderir, hatalı illeri 30 sn bekleyip tekrar dener, döngü sonunda `GEMINI_API_KEY` varsa `run_cleanup()` çağırır.
- `src/scraper.py` — `httpx` + `BeautifulSoup4` ile aktif illeri (`<select id="city-dropdown">`) bulur ve `?idId=<id>&il=<name>` URL'lerini tarar (`isci` ve `memur` için `fetch_province_links` / `fetch_memur_province_links`). WAF koruması için tutarlı tarayıcı header'ları ve `WafBlockedError` algılaması içerir. Memur PDF'leri `/app/downloads/memur/<il>/` altına indirilir.
- `src/pdf_parser.py` — İşçi (`extract_ilan_details`) ve memur (`extract_memur_details`) PDF'lerini sayfa sayfa (maks. 5 sayfa) okur. Öncelik sırası:
  1. **Gemini Vision** (`GEMINI_MODEL`, varsayılan `gemini-3.5-flash-lite`, `temperature: 0`, JSON çıktı)
  2. **PyMuPDF** (metin tabanlı PDF)
  3. **Tesseract OCR** (`lang="tur"`, çoklu DPI/PSM fallback)
  Çok pozisyonlu PDF'ler tek mesajda madde listesi olarak birleştirilir. Memur ilanlarında ek olarak `kpss_bilgisi`, `egitim_sartlari`, `ozel_sartlar` çıkarılır.
- `src/database.py` — `SQLAlchemy 2.0` ORM (`psycopg2-binary`), `init_db()` içinde otomatik tablo oluşturma ve hafif `ALTER TABLE` migration'ları.
- `src/notifier.py` — Telegram `sendMessage` (PDF eki **gönderilmez**; link etiketi `İlan Bağlantısı`), `tenacity` SSL/ağ retry.
- `src/bot_commands.py` — Arka plan `getUpdates` long-polling dinleyicisi (`/start`, `/yardim`, `/iller`, `/il <il_adi>`, `/memur`, `/isci`, `/ilanlar`). `API_BASE_URL` tanımlıysa veriyi FastAPI'den (`GET /ilanlar`) çeker; hata durumunda PostgreSQL'e düşer.
- `src/api.py` — FastAPI REST servisi (`uvicorn src.api:app --host 0.0.0.0 --port 8000`).
- `src/cleanup_db.py` — `gemini_temizlendi = FALSE` olan kayıtları Gemini'ye paketler halinde (varsayılan 25) gönderip standartlaştırır. `503`/`429` hatasında 3 kez retry yapar ve paket boyutunu küçültür (`25 → 12 → 6 → 5`). `--dry-run` ve `--batch-size` parametrelerini destekler.
- `src/backfill_ocr.py` — Eksik/bozuk (`meslek_adi` boş, `Belirtilmemiş`, `acik_is_sayisi = 'ı'`) kayıtların PDF'lerini tekrar okuyup DB'yi ve Telegram'ı günceller.

## 3. Veritabanı Şeması (PostgreSQL 16)
### `ilanlar`
- `id`, `ilan_turu` (`VARCHAR(20)`, default `'isci'`, idx: `isci` / `memur`), `il` (idx), `ilce`, `kurum_adi`, `baslik`, `yayin_tarihi`, `son_basvuru_tarihi`
- `meslek_adi` (`VARCHAR(500)`), `acik_is_sayisi` (`VARCHAR(50)`), `basvuru_tarihleri` (`VARCHAR(120)`)
- `kpss_bilgisi` (`VARCHAR(200)`), `egitim_sartlari` (`TEXT`), `ozel_sartlar` (`TEXT`)
- `pdf_url`, `pdf_url_hash` (`UNIQUE INDEX`, SHA-256 — tekrar indirme/gönderme kontrolü)
- `dosya_yolu` (`/app/downloads/<il>/<dosya>.pdf`)
- `telegram_gonderildi` (`BOOLEAN`, default `false`, idx)
- `gemini_temizlendi` (`BOOLEAN`, default `false`, idx)
- `olusturulma_zamani` (`TIMESTAMPTZ`)

### `log`
- `id`, `seviye`, `modul`, `il`, `url`, `hata_mesaji`, `olusturulma_zamani`

## 4. FastAPI Uç Noktaları (`src/api.py` — `http://127.0.0.1:8000`)
- `GET http://127.0.0.1:8000/docs` — Swagger UI (interaktif API dokümantasyonu)
- `GET http://127.0.0.1:8000/redoc` — ReDoc API dokümantasyonu
- `GET http://127.0.0.1:8000/openapi.json` — OpenAPI JSON şeması
- `GET http://127.0.0.1:8000/health` — DB sağlık kontrolü
- `GET http://127.0.0.1:8000/istatistikler` — `isci` ve `memur` toplam/aktif ilan sayıları
- `GET http://127.0.0.1:8000/iller?aktif_sadece=true&ilan_turu=memur` — Aktif ilanı olan iller ve sayıları (`ilan_turu` opsiyonel: `isci` / `memur`)
- `GET http://127.0.0.1:8000/ilanlar?il=istanbul&ilan_turu=memur&aktif_sadece=true&limit=100&offset=0` — Filtreli ilan listesi
- `GET http://127.0.0.1:8000/ilanlar/{ilan_id}` — Tekil ilan detayı
- `GET http://127.0.0.1:8000/loglar?limit=50` — Son hata/uyarı logları

## 5. Önemli Ortam Değişkenleri (`.env`)
- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` (opsiyonel `DATABASE_URL`)
- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
- `GEMINI_API_KEY`, `GEMINI_MODEL` (varsayılan `gemini-3.5-flash-lite`)
- `API_BASE_URL` — Docker içinde **`http://api:8000`** kullanılmalı (dış domain hairpin NAT / self-signed SSL hatası verebilir).
- `CHECK_INTERVAL_MINUTES=60`, `RUN_ONLY_ONCE=false`, `TARGET_CITIES=`, `FORCE_RESEND=false`, `LOG_LEVEL=INFO`

## 6. Sık Kullanılan Komutlar
```bash
# Başlatma / Güncelleme
git pull
docker compose up -d --build

# Sadece bot veya api güncelleme
docker compose up -d --build app
docker compose up -d --build api

# Log takibi
docker compose logs -f api app

# Tek seferlik temizleme / OCR backfill
docker compose run --rm --no-deps app python -m src.cleanup_db --dry-run
docker compose run --rm --no-deps app python -m src.cleanup_db
docker compose run --rm --no-deps app python -m src.backfill_ocr
```

## 7. Bilinen Kurallar ve Dikkat Edilecekler
- `.env` ve `downloads/` dizini `.gitignore` içindedir; asla commit etme.
- Telegram token veya Gemini API anahtarını yanıtlarda açıkça tekrar etme.
- İŞKUR WAF, çıplak `User-Agent: Mozilla/5.0` isteklerini HTTP `200 Request Rejected` ile engeller.
- `models/gemini-2.5-flash` yeni kullanıcılar için 404 döner; `gemini-3.5-flash-lite` kullanılır.
- `docker-compose.yml` içinde `db` portu `127.0.0.1:5432:5432`, `api` portu `8000:8000` olarak ayarlıdır.

# AGENTS.md — İŞKUR Kurumdışı Kamu İşçi Alım İlanları Botu

Bu dosya, yapay zeka asistanlarının projeyi her seferinde tüm kaynak kodları yeniden okumadan hızlı ve doğru şekilde anlaması için özet mimari ve kuralları içerir.

## 1. Proje Özeti
- **Amaç:** İŞKUR'daki aktif **Kurumdışı Kamu İşçi Alım İlanları** (`ilan_turu=isci`) ve **Kamu Memur Alım İlanları** (`ilan_turu=memur`) sayfalarını saatlik olarak tarayan, PDF'lerden meslek/kadro/sayı/tarih/KPSS bilgisi çıkaran, PostgreSQL'e kaydeden, FastAPI üzerinden sunan ve Telegram'a bildirim/komut yanıtı veren Python 3.13 Docker Compose uygulaması.
- **Depo:** `https://github.com/gokhanyilmaz74/iskur_kurumdisi_is_ilanlari_bot.git` (`main` branch).
- **Sunucu:** Ubuntu, Docker Compose (`iskur_postgres`, `iskur_bot`, `iskur_api`).

## 2. Dosya Haritası
- `src/__init__.py` — Paket işaretçisi.
- `src/domain.py` — Sıfır harici bağımlılıklı saf domain yardımcıları (`slugify_tr`, `slugify_city`, `compute_url_hash`, `today_tr`, `parse_deadline_date`, `compute_son_basvuru_date`, `is_listing_active`).
- `src/text_utils.py` — Türkçe büyük/küçük harf dönüşümü (`tr_lower`, `tr_upper`), `tr_title_case` (`ÂâÎîÛû` destekli) ve `clean_kurum_adi` kurum adı normalizasyonu.
- `src/main.py` — `APScheduler` orkestrasyonu (başlangıçta + her `CHECK_INTERVAL_MINUTES >= 1` dakikada bir tarama, `SIGTERM`/`SIGINT` düzgün kapanma, `misfire_grace_time=300`). `process_province` / `scan_category` / `send_pending_notifications` ile `TARGET_CITIES` izolasyonu sağlar, `FORCE_RESEND` destekler, `GEMINI_API_KEY` varsa bildirimlerden önce `run_cleanup()` çağırır, hatalı illeri 30 sn bekleyip tekrar dener.
- `src/scraper.py` — `httpx` (`follow_redirects=False`, en fazla 5 hop SSRF doğrulamalı yönlendirme) + `BeautifulSoup4` ile aktif illeri (`<select id="city-dropdown">`) bulur ve `?idId=<id>&il=<name>` URL'lerini tarar (`isci` ve `memur`). WAF koruması için tutarlı tarayıcı header'ları ve `WafBlockedError` algılaması içerir. İşçi PDF'leri `/app/downloads/<il>/`, memur PDF'leri `/app/downloads/memur/<il>/` (`DOWNLOAD_DIR`, `downloads_data` named volume) altına atomik `.pdf.part` ile indirilir (`MAX_PDF_BYTES` ve `%PDF` kontrolü).
- `src/pdf_parser.py` — İşçi (`extract_ilan_details`) ve memur (`extract_memur_details`) PDF'lerini sayfa sayfa (maks. 5 sayfa) okur. Öncelik sırası:
  1. **Gemini Vision** (`GEMINI_MODEL`, varsayılan `gemini-3.5-flash-lite`, `x-goog-api-key` header, `temperature: 0`, JSON çıktı)
  2. **PyMuPDF** (metin tabanlı PDF)
  3. **Tesseract OCR** (`lang="tur"`, hem işçi hem memur için ortak 3 stratejili çoklu DPI/PSM fallback: `(200, 6, False)`, `(300, 6, False)`, `(250, 4, True)` — 3. stratejide `ImageOps.autocontrast`)
  Çok pozisyonlu PDF'ler tek mesajda madde listesi olarak birleştirilir. Memur ilanlarında ek olarak `kpss_bilgisi`, `egitim_sartlari`, `ozel_sartlar` çıkarılır.
- `src/database.py` — `SQLAlchemy 2.0` ORM (`psycopg2-binary`), `URL.create` ile güvenli bağlantı, lazy engine/session (`get_engine()`, `SessionLocal()`), `init_db()` içinde PostgreSQL transaction-scoped advisory lock (`pg_advisory_xact_lock`) ile idempotent DDL/backfill ve `Ilan` `before_insert`/`before_update` event listener'ları.
- `src/notifier.py` — Telegram `sendMessage` (`format_ilan_caption` HTML kaçış öncesi akıllı kırpma, PDF eki **gönderilmez**, link etiketi `İlan Bağlantısı`), `tenacity` ile ağ/`429`/`5xx` retry.
- `src/bot_commands.py` — Arka plan `getUpdates` long-polling dinleyicisi (`/start`, `/help`, `/yardim`, `/iller`, `/il <il_adi>`, `/memur`, `/isci`, `/ilanlar`; `@botname` soyma ve grup sohbetlerinde slash-olmayan mesajları yoksayma). `API_BASE_URL` tanımlıysa veriyi sayfalı `GET /ilanlar` ve `GET /iller` üzerinden çeker; hata durumunda PostgreSQL'e düşer.
- `src/api.py` — FastAPI REST servisi (`uvicorn src.api:app --host 0.0.0.0 --port 8000`). Yalnızca `src/domain.py` ve `src/database.py` import eder (`bot_commands`/`scraper` importu yoktur). SQL düzeyinde filtreleme/gruplama/sayfalama, güvenlik header'ları, `SKIP_INIT_DB` desteği.
- `src/cleanup_db.py` — `gemini_temizlendi = FALSE` olan kayıtları Gemini'ye paketler halinde (varsayılan 25) gönderip standartlaştırır (`memur` kayıtlarında `kpss_bilgisi` salt okunur bağlam olarak korunur). `503`/`429` hatasında retry yapar ve paket boyutunu küçültür (`25 → 12 → 6 → 5`). `--dry-run` ve `--batch-size` parametrelerini destekler.
- `src/backfill_ocr.py` — Eksik/bozuk kayıtların PDF'lerini (`isci` -> `extract_ilan_details`, `memur` -> `extract_memur_details`) tekrar okuyup DB'yi (`son_basvuru_date` dahil) günceller ve sadece `telegram_gonderildi = FALSE` ise bildirim gönderir.
- `tests/` — `unittest` tabanlı birim test paketi (`tests/_compat.py`, `test_domain_text.py`, `test_database.py`, `test_scraper.py`, `test_pdf_parser.py`, `test_notifier_bot.py`, `test_api.py`, `test_maintenance_main.py`).

## 3. Veritabanı Şeması (PostgreSQL 16)
### `ilanlar`
- `id`, `ilan_turu` (`VARCHAR(20)`, default `'isci'`, idx: `isci` / `memur`), `il` (idx), `il_slug` (`VARCHAR(40)`, idx), `ilce`, `kurum_adi`, `baslik`, `yayin_tarihi`, `son_basvuru_tarihi`, `son_basvuru_date` (`DATE`, nullable, idx)
- `meslek_adi` (`VARCHAR(500)`), `acik_is_sayisi` (`VARCHAR(50)`), `basvuru_tarihleri` (`VARCHAR(120)`)
- `kpss_bilgisi` (`VARCHAR(200)`), `egitim_sartlari` (`TEXT`), `ozel_sartlar` (`TEXT`)
- `pdf_url`, `pdf_url_hash` (`UNIQUE INDEX`, SHA-256 — tekrar indirme/gönderme kontrolü)
- `dosya_yolu` (`/app/downloads/<il>/<dosya>.pdf` veya `/app/downloads/memur/<il>/<dosya>.pdf`)
- `telegram_gonderildi` (`BOOLEAN`, default `false`, idx)
- `gemini_temizlendi` (`BOOLEAN`, default `false`, idx)
- `olusturulma_zamani` (`TIMESTAMPTZ`)

### `log`
- `id`, `seviye`, `modul`, `il`, `url`, `hata_mesaji`, `olusturulma_zamani`

## 4. FastAPI Uç Noktaları (`src/api.py` — `http://127.0.0.1:8000`)
- `GET http://127.0.0.1:8000/docs` — Swagger UI (interaktif API dokümantasyonu)
- `GET http://127.0.0.1:8000/redoc` — ReDoc API dokümantasyonu
- `GET http://127.0.0.1:8000/openapi.json` — OpenAPI JSON şeması
- `GET http://127.0.0.1:8000/health` — DB sağlık kontrolü (DB hatasında `503`)
- `GET http://127.0.0.1:8000/istatistikler` — `isci` ve `memur` toplam/aktif ilan sayıları
- `GET http://127.0.0.1:8000/iller?aktif_sadece=true&ilan_turu=memur` — Aktif ilanı olan iller ve sayıları (`ilan_turu` opsiyonel: `isci` / `memur`, geçersizde `422`)
- `GET http://127.0.0.1:8000/ilanlar?il=istanbul&ilan_turu=memur&aktif_sadece=true&limit=100&offset=0` — Filtreli ilan listesi
- `GET http://127.0.0.1:8000/ilanlar/{ilan_id}` — Tekil ilan detayı
- `GET http://127.0.0.1:8000/loglar?limit=50` — Son hata/uyarı logları (`X-API-Key: <ADMIN_API_KEY>` header'ı zorunludur; tanımlı değilse veya eşleşmezse `403`)

## 5. Önemli Ortam Değişkenleri (`.env`)
- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_HOST`, `POSTGRES_PORT` (opsiyonel `DATABASE_URL`)
- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
- `GEMINI_API_KEY`, `GEMINI_MODEL` (varsayılan `gemini-3.5-flash-lite`)
- `ADMIN_API_KEY` (`GET /loglar` için `X-API-Key` koruması)
- `API_BASE_URL` — Docker içinde **`http://api:8000`** kullanılmalı (dış domain hairpin NAT / self-signed SSL hatası verebilir).
- `TARGET_CITIES=`, `FORCE_RESEND=false`, `MAX_PDF_BYTES=26214400`, `DOWNLOAD_DIR=/app/downloads`
- `CHECK_INTERVAL_MINUTES=60`, `RUN_ONLY_ONCE=false`, `LOG_LEVEL=INFO`

## 6. Sık Kullanılan Komutlar
```bash
# Başlatma / Güncelleme
git pull
docker compose up -d --build

# Mevcut ./downloads/* PDF'lerini downloads_data named volume'una taşıma
docker compose create app
docker compose cp ./downloads/. app:/app/downloads/
docker compose run --rm --no-deps --user root app chown -R 1000:1000 /app/downloads

# Sadece bot veya api güncelleme
docker compose up -d --build app
docker compose up -d --build api

# Log takibi
docker compose logs -f api app

# Tek seferlik temizleme / OCR backfill / testler
docker compose run --rm --no-deps app python -m src.cleanup_db --dry-run
docker compose run --rm --no-deps app python -m src.cleanup_db
docker compose run --rm --no-deps app python -m src.backfill_ocr
python -m unittest discover -s tests -v
```

## 7. Bilinen Kurallar ve Dikkat Edilecekler
- `.env`, `.env.*` (`.env.example` hariç) ve `downloads/` dizini `.gitignore` içindedir; asla commit etme veya `.env` içeriğini okuma/gösterme.
- Telegram token, Gemini API anahtarı, PostgreSQL parolası veya `ADMIN_API_KEY` değerlerini yanıtlarda açıkça tekrar etme.
- İŞKUR WAF, çıplak `User-Agent: Mozilla/5.0` isteklerini HTTP `200 Request Rejected` ile engeller.
- `models/gemini-2.5-flash` yeni kullanıcılar için 404 döner; `gemini-3.5-flash-lite` kullanılır.
- `Dockerfile` çok aşamalıdır (`base` -> `api` (`requirements-api.txt`) ve varsayılan son aşama `bot` (`requirements.txt`), `python:3.13-slim-bookworm`, non-root `appuser` UID 1000).
- `docker-compose.yml` içinde `db` portu `127.0.0.1:5432:5432`, `api` portu `127.0.0.1:8000:8000`, PDF depolama ise `downloads_data:/app/downloads` named volume olarak ayarlıdır.

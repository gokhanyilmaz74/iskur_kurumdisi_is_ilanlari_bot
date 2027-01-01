# İŞKUR Kamu Memur & Kurumdışı İşçi Alım İlanları Botu

İŞKUR üzerindeki aktif **Kurumdışı Kamu İşçi Alım İlanları** (`ilan_turu=isci`) ve **Kamu Memur Alım İlanları** (`ilan_turu=memur`) sayfalarını saatlik olarak tarayan, PDF'lerden kadro/meslek/sayı/tarih/KPSS bilgilerini çıkaran, **PostgreSQL** veritabanına kaydeden, **FastAPI** üzerinden sunan ve **Telegram** ile bildirim/komut yanıtı veren Docker Compose uygulaması.

## Özellikler
- **Çift Kategori Tarama (Bağımsız):**
  - Kurumdışı Kamu İşçi: `https://www.iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/`
  - Kamu Memur: `https://www.iskur.gov.tr/ilanlar/kamu-memur-alim-ilanlari/`
  - Bir kategorideki veya ildeki hata diğerini durdurmaz; hatalı iller 30 sn bekletilip tekrar denenir.
- **Akıllı PDF Analizi (`src/pdf_parser.py`):**
  1. **Gemini Vision** (`GEMINI_MODEL`, varsayılan `gemini-3.5-flash-lite`, `x-goog-api-key` header, `429`/`503` retry)
  2. **PyMuPDF** (metin tabanlı PDF)
  3. **Tesseract OCR** (`lang="tur"`, çoklu DPI/PSM fallback)
  - Çoklu kadro/pozisyon içeren PDF'ler tek mesajda madde listesi olarak birleştirilir.
- **Otomatik DB Temizleme (`src/cleanup_db.py`):**
  - `gemini_temizlendi = FALSE` kayıtlarını 25'erli paketler halinde standartlaştırır (`503`/`429` hatasında 3 kez retry + kademeli paket küçültme: `25 → 12 → 6 → 5`).
- **Mükerrer Kayıt Engelleme:**
  - `pdf_url_hash` (SHA-256 `UNIQUE INDEX`) ile aynı ilan tekrar indirilmez ve Telegram'a tekrar gönderilmez (`memur` kayıtları `memur:<url>` olarak adlandırılır).
- **Güvenlik Sertleştirmeleri:**
  - Non-root Docker kullanıcısı (`appuser`, UID `1000`) ve `.dockerignore`
  - SSRF koruması (sadece `https://*.iskur.gov.tr`), path traversal koruması, stream boyut sınırı (`MAX_PDF_BYTES`, varsayılan `25 MB`) ve `%PDF` magic byte kontrolü
  - `GEMINI_API_KEY` URL parametresi yerine `x-goog-api-key` HTTP header'ında gönderilir
  - `GET /loglar` ucu `ADMIN_API_KEY` (`X-API-Key` header) ile korunur (tanımlı değilse `403`)
  - Telegram komutlarında `chat_id` bazlı `2 sn` rate limiting

## Telegram Komutları
- `/start`, `/yardim` — Hoş geldiniz mesajı ve komut listesi
- `/iller` — Günü geçmemiş ilanı olan iller ve sayıları
- `/il <il_adi>` (veya doğrudan il adı) — İlgili ildeki aktif ilanlar
- `/memur` — Güncel kamu memur alım ilanları
- `/isci` — Güncel kurumdışı kamu işçi alım ilanları
- `/ilanlar` — Her iki ilan türünü birlikte listeler

> **Not:** PDF dosyaları Telegram'a ek olarak **gönderilmez**; yalnızca **İlan Bağlantısı** paylaşılır.

## FastAPI Uç Noktaları (`http://127.0.0.1:8000`)
- `GET /docs` — Swagger UI
- `GET /redoc` — ReDoc
- `GET /openapi.json` — OpenAPI JSON şeması
- `GET /health` — DB sağlık kontrolü
- `GET /istatistikler` — `isci` ve `memur` toplam/aktif ilan sayıları
- `GET /iller?aktif_sadece=true&ilan_turu=memur` — Aktif ilanı olan iller (`ilan_turu` opsiyonel)
- `GET /ilanlar?il=istanbul&ilan_turu=memur&aktif_sadece=true&limit=100&offset=0` — Filtreli ilan listesi
- `GET /ilanlar/{ilan_id}` — Tekil ilan detayı
- `GET /loglar?limit=50` — Son hata/uyarı logları (`X-API-Key: <ADMIN_API_KEY>` gerekir)

## Kurulum ve Çalıştırma
```bash
git clone https://github.com/gokhanyilmaz74/iskur_kurumdisi_is_ilanlari_bot.git
cd iskur_kurumdisi_is_ilanlari_bot

cp .env.example .env
vi .env
# .env içindeki TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, GEMINI_API_KEY ve POSTGRES_* alanlarını doldurun.

# Non-root (appuser UID 1000) için downloads dizin izinleri
sudo chown -R 1000:1000 ./downloads

# Başlat / Güncelle
docker compose up -d --build

# Log takibi
docker compose logs -f api app
```

### Tek Seferlik Yardımcı Komutlar
```bash
# DB alanlarını Gemini ile standartlaştır (önizleme / uygula)
docker compose run --rm --no-deps app python -m src.cleanup_db --dry-run
docker compose run --rm --no-deps app python -m src.cleanup_db

# Eksik/bozuk PDF kayıtlarını tekrar oku
docker compose run --rm --no-deps app python -m src.backfill_ocr
```

## Önemli Ortam Değişkenleri (`.env`)
| Değişken | Açıklama |
| :--- | :--- |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | PostgreSQL bağlantı bilgileri |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Telegram bot ve hedef grup/sohbet ID |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | Gemini API anahtarı ve model (`gemini-3.5-flash-lite`) |
| `API_BASE_URL` | Docker içinde `http://api:8000` önerilir |
| `ADMIN_API_KEY` | `GET /loglar` ucunu korumak için opsiyonel anahtar |
| `CHECK_INTERVAL_MINUTES` | Tarama periyodu (varsayılan `60`) |
| `TARGET_CITIES` | Opsiyonel il filtresi (ör. `adana,ankara`) |
| `RUN_ONLY_ONCE` / `FORCE_RESEND` | Test amaçlı tek seferlik / yeniden gönderim bayrakları |

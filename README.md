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
  3. **Tesseract OCR** (`lang="tur"`): Hem işçi (`extract_ilan_details`) hem memur (`extract_memur_details`) ilanlarında eksik veya bozuk okunan alanlar/sayfalar için ortak 3 stratejili çoklu DPI/PSM fallback (`(200, PSM 6)`, `(300, PSM 6)`, `(250, PSM 4 + autocontrast)`) uygulanır.
  - Çoklu kadro/pozisyon içeren PDF'ler tek mesajda madde listesi olarak birleştirilir.
- **Otomatik DB Temizleme (`src/cleanup_db.py`):**
  - `GEMINI_API_KEY` tanımlıysa yeni kayıtlar için bildirimlerden önce çalıştırılır ve `gemini_temizlendi = FALSE` kayıtlarını 25'erli paketler halinde standartlaştırır (`503`/`429` hatasında retry + kademeli paket küçültme: `25 → 12 → 6 → 5`).
- **Mükerrer Kayıt Engelleme:**
  - `pdf_url_hash` (SHA-256 `UNIQUE INDEX`) ile aynı ilan tekrar indirilmez ve Telegram'a tekrar gönderilmez (`memur` kayıtları `memur:<url>` olarak adlandırılır; PDF'ler `downloads_data` volume'u altında işçi için `/app/downloads/<il>/`, memur için `/app/downloads/memur/<il>/` yoluna kaydedilir).
- **Güvenlik Sertleştirmeleri:**
  - Çok aşamalı `Dockerfile` (`api` ve `bot` stage'leri), non-root Docker kullanıcısı (`appuser`, UID `1000`) ve `.dockerignore`
  - SSRF koruması (sadece `https://*.iskur.gov.tr`, yönlendirmeler dahil hop-by-hop doğrulama), path traversal koruması, stream boyut sınırı (`MAX_PDF_BYTES`, varsayılan `25 MB`), atomik `.pdf.part` yazımı ve `%PDF` magic byte kontrolü
  - `GEMINI_API_KEY` URL parametresi yerine `x-goog-api-key` HTTP header'ında gönderilir
  - `GET /loglar` ucu `ADMIN_API_KEY` (`X-API-Key` header) ile korunur (tanımlı değilse veya eşleşmezse `403` döner)
  - `api` ve `db` portları yalnızca loopback arayüzüne (`127.0.0.1:8000:8000`, `127.0.0.1:5432:5432`) bağlanır; dış erişim için ters vekil (Nginx/Caddy) önerilir
  - Telegram komutlarında `chat_id` bazlı `2 sn` rate limiting

## Telegram Komutları
- `/start`, `/yardim`, `/help` — Hoş geldiniz mesajı ve komut listesi
- `/iller` — Günü geçmemiş ilanı olan iller ve sayıları
- `/il <il_adi>` (veya özel sohbetlerde doğrudan il adı) — İlgili ildeki aktif ilanlar
- `/memur` — Güncel kamu memur alım ilanları
- `/isci` — Güncel kurumdışı kamu işçi alım ilanları
- `/ilanlar` — Her iki ilan türünü birlikte listeler

> **Not:** PDF dosyaları Telegram'a ek olarak **gönderilmez**; yalnızca **İlan Bağlantısı** paylaşılır.

## FastAPI Uç Noktaları (`http://127.0.0.1:8000`)
- `GET /docs` — Swagger UI
- `GET /redoc` — ReDoc
- `GET /openapi.json` — OpenAPI JSON şeması
- `GET /health` — DB sağlık kontrolü (DB erişilemezse HTTP `503`)
- `GET /istatistikler` — `isci` ve `memur` toplam/aktif ilan sayıları
- `GET /iller?aktif_sadece=true&ilan_turu=memur` — Aktif ilanı olan iller (`ilan_turu`: `isci` veya `memur`, geçersiz değerde `422`)
- `GET /ilanlar?il=istanbul&ilan_turu=memur&aktif_sadece=true&limit=100&offset=0` — SQL üzerinden filtrelenmiş/sayfalanmış ilan listesi
- `GET /ilanlar/{ilan_id}` — Tekil ilan detayı
- `GET /loglar?limit=50` — Son hata/uyarı logları (`X-API-Key: <ADMIN_API_KEY>` gerekir)

## Kurulum ve Çalıştırma
```bash
git clone https://github.com/gokhanyilmaz74/iskur_kurumdisi_is_ilanlari_bot.git
cd iskur_kurumdisi_is_ilanlari_bot

cp .env.example .env
vi .env
# .env içindeki POSTGRES_PASSWORD, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
# GEMINI_API_KEY ve ADMIN_API_KEY alanlarını doldurun.

# Başlat / Güncelle (PDF'ler otomatik olarak downloads_data named volume içinde saklanır)
docker compose up -d --build

# Log takibi
docker compose logs -f api app
```

### Mevcut `./downloads` Klasöründen `downloads_data` Volume'una Taşıma (Yükseltme)
Önceki sürümlerde `./downloads:/app/downloads` bind mount kullanıyorsanız, mevcut PDF'leri yeni `downloads_data` Docker named volume'una kopyalamak için şu adımları izleyin:

```bash
# 1. Konteynerleri ve downloads_data volume'unu oluşturun (henüz başlatmadan)
docker compose create app

# 2. Mevcut ./downloads/* içeriğini volume içine kopyalayın
docker compose cp ./downloads/. app:/app/downloads/

# 3. Dosya sahipliğini non-root appuser (UID 1000) olarak güncelleyin
docker compose run --rm --no-deps --user root app chown -R 1000:1000 /app/downloads

# 4. Servisleri başlatın
docker compose up -d
```

### Tek Seferlik Yardımcı ve Test Komutları
```bash
# DB alanlarını Gemini ile standartlaştır (önizleme / uygula)
docker compose run --rm --no-deps app python -m src.cleanup_db --dry-run
docker compose run --rm --no-deps app python -m src.cleanup_db

# Eksik/bozuk PDF kayıtlarını tekrar oku (işçi ve memur dahil)
docker compose run --rm --no-deps app python -m src.backfill_ocr

# Birim testlerini çalıştır
python -m unittest discover -s tests -v
```

## Önemli Ortam Değişkenleri (`.env`)
| Değişken | Varsayılan | Açıklama |
| :--- | :--- | :--- |
| `POSTGRES_USER` | `iskur_user` | PostgreSQL kullanıcı adı |
| `POSTGRES_PASSWORD` | _(boş)_ | PostgreSQL parolası (üretimde güçlü bir değer girin) |
| `POSTGRES_DB` | `iskur_db` | PostgreSQL veritabanı adı |
| `POSTGRES_HOST` | `db` | PostgreSQL sunucu adresi |
| `POSTGRES_PORT` | `5432` | PostgreSQL portu |
| `DATABASE_URL` | _(opsiyonel)_ | Harici PostgreSQL bağlantı URL'si (tanımlıysa `POSTGRES_*` yerine kullanılır) |
| `TELEGRAM_BOT_TOKEN` | _(boş)_ | Telegram Bot API token |
| `TELEGRAM_CHAT_ID` | _(boş)_ | Bildirimlerin gönderileceği Telegram sohbet/grup ID |
| `GEMINI_API_KEY` | _(boş)_ | 1. öncelik PDF çıkarımı ve otomatik DB temizleme için Gemini API anahtarı |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Kullanılacak Gemini model adı |
| `ADMIN_API_KEY` | _(boş)_ | `GET /loglar` ucu için `X-API-Key` doğrulama anahtarı (boşsa `403`) |
| `API_BASE_URL` | `http://api:8000` | Bot komut dinleyicisinin FastAPI adresi (Docker içinde `http://api:8000`) |
| `TARGET_CITIES` | _(boş)_ | Opsiyonel il filtresi (virgülle ayrılmış, ör. `adana,ankara`) |
| `FORCE_RESEND` | `false` | `true` ise mevcut kayıtlar da güncellenip yeniden Telegram'a gönderilir |
| `MAX_PDF_BYTES` | `26214400` | İndirilecek maksimum PDF boyutu (byte, varsayılan `25 MB`) |
| `DOWNLOAD_DIR` | `/app/downloads` | İndirilen PDF dosyalarının kök dizini |
| `CHECK_INTERVAL_MINUTES` | `60` | Tarama periyodu (dakika, en az `1`) |
| `RUN_ONLY_ONCE` | `false` | `true` ise tek tarama döngüsü çalıştırıp çıkar |
| `LOG_LEVEL` | `INFO` | Log seviyesi (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

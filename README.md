# İŞKUR Kurumdışı Kamu İşçi Alım İlanları Takip ve Telegram Bildirim Botu

Bu uygulama, [İŞKUR Kurumdışı Kamu İşçi Alım İlanları](https://www.iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/) sayfasını belirli aralıklarla tarar, yeni ilanları ve ekindeki PDF dosyalarını **PostgreSQL** veritabanına kaydedip `/app/downloads/<il>/` klasörüne indirir ve **Telegram** üzerinden bildirim olarak gönderir.

## Proje Yapısı

```text
.
├── src/
│   ├── __init__.py
│   ├── database.py   # SQLAlchemy 2.0 PostgreSQL modeli (ilanlar) ve CRUD işlemleri
│   ├── scraper.py    # İŞKUR scraping, HTML parsing, PDF indirme ve anti-ban mantığı
│   ├── notifier.py   # Telegram Bot API (sendDocument / sendMessage) servisi
│   └── main.py       # APScheduler zamanlayıcı ve orkestrasyon
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
└── README.md
```

## Kurulum ve Çalıştırma (Ubuntu + Docker Compose)

1. **Ortam değişkenlerini oluşturun:**
   ```bash
   cp .env.example .env
   nano .env
   ```
   `POSTGRES_PASSWORD`, `TELEGRAM_BOT_TOKEN` ve `TELEGRAM_CHAT_ID` değerlerini doldurun.

2. **Uygulamayı başlatın:**
   ```bash
   docker compose up -d --build
   ```

3. **Logları takip edin:**
   ```bash
   docker compose logs -f app
   ```

4. **Tek seferlik manuel test:**
   ```bash
   docker compose run --rm -e RUN_ONLY_ONCE=true app
   ```

## Telegram Bot Token ve Chat ID Alma

1. Telegram'da `@BotFather` ile sohbet başlatın ve `/newbot` komutunu gönderin.
2. Bot adı ve kullanıcı adını belirleyin; size verilen `HTTP API Token` değerini `TELEGRAM_BOT_TOKEN` olarak `.env` dosyasına yazın.
3. Kişisel veya grup sohbet ID'nizi öğrenmek için bota bir mesaj gönderdikten sonra tarayıcıda şu adresi açın:
   ```text
   https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getUpdates
   ```
   JSON çıktısındaki `chat.id` değerini `TELEGRAM_CHAT_ID` alanına yazın.

## Harici PostgreSQL Kullanımı

`.env` dosyasında `DATABASE_URL` değerini harici PostgreSQL sunucunuza göre güncelleyebilirsiniz:
```env
DATABASE_URL=postgresql+psycopg2://kullanici:sifre@harici-sunucu:5432/veritabani_adi
```

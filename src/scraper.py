import logging
import os
import random
import re
import time
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.database import compute_url_hash

logger = logging.getLogger(__name__)

BASE_URL = "https://www.iskur.gov.tr"
LISTING_URL = "https://www.iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/"
MEMUR_LISTING_URL = "https://www.iskur.gov.tr/ilanlar/kamu-memur-alim-ilanlari/"
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/app/downloads"))

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
]

TURKISH_CHAR_MAP = str.maketrans(
    {
        "ç": "c",
        "Ç": "C",
        "ğ": "g",
        "Ğ": "G",
        "ı": "i",
        "İ": "I",
        "ö": "o",
        "Ö": "O",
        "ş": "s",
        "Ş": "S",
        "ü": "u",
        "Ü": "U",
    }
)


def slugify_tr(text: str, max_len: int = 80) -> str:
    """Convert Turkish text to a safe ASCII filename/directory slug."""
    text = text.translate(TURKISH_CHAR_MAP)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = text.strip("_")
    if not text:
        text = "ilan"
    return text[:max_len].strip("_")


def build_headers(referer: Optional[str] = None) -> Dict[str, str]:
    # Full browser headers are required; iskur.gov.tr WAF rejects bare User-Agents
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def polite_sleep(min_s: float = 2.0, max_s: float = 5.0) -> None:
    delay = random.uniform(min_s, max_s)
    logger.debug("Rate limit beklemesi: %.2f sn", delay)
    time.sleep(delay)


MAX_PDF_BYTES = int(os.getenv("MAX_PDF_BYTES", str(25 * 1024 * 1024)))
ALLOWED_HOSTS = ("iskur.gov.tr",)


def _validate_iskur_url(url: str) -> None:
    """Allow only HTTPS downloads from iskur.gov.tr and its subdomains (SSRF protection)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(
        host == allowed or host.endswith(f".{allowed}") for allowed in ALLOWED_HOSTS
    ):
        raise ValueError(f"İzin verilmeyen indirme URL'si reddedildi: {url}")


class WafBlockedError(Exception):
    """Raised when İŞKUR WAF/server rejects or temporarily blocks a request."""


class IskurScraper:
    """Scraper for İŞKUR Kurumdışı Kamu İşçi Alım İlanları."""

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout
        # Use a single consistent User-Agent per session (rotating per request triggers WAF)
        self.user_agent = random.choice(USER_AGENTS)
        self.client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=True,
            headers=self._session_headers(),
        )

    def _session_headers(self, referer: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
            "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }
        if referer:
            headers["Referer"] = referer
        return headers

    def close(self) -> None:
        self.client.close()

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=20),
        retry=retry_if_exception_type((httpx.RequestError, httpx.HTTPStatusError)),
        reraise=True,
    )
    def _fetch(self, url: str, referer: Optional[str] = None) -> httpx.Response:
        headers = self._session_headers(referer=referer)
        resp = self.client.get(url, headers=headers)
        if resp.status_code in (429, 500, 502, 503, 504):
            logger.warning("Geçici HTTP %s hatası: %s — yeniden denenecek", resp.status_code, url)
            resp.raise_for_status()
        resp.raise_for_status()

        # Detect F5/WAF rejection or outage pages that return HTTP 200
        content_type = resp.headers.get("content-type", "").lower()
        if "text/html" in content_type:
            snippet = resp.text[:2000].lower()
            if "request rejected" in snippet or "the service is unavailable" in snippet:
                raise WafBlockedError(
                    f"İŞKUR WAF/sunucu engeli veya geçici kesinti tespit edildi: {url}"
                )
        return resp

    def fetch_province_links(self, listing_url: str = LISTING_URL) -> List[Tuple[str, str]]:
        """
        Fetch the main listing page and extract active (province_name, province_url) pairs.
        The site filters provinces via query string: ?idId=<city_id>&il=<city_name>.
        Provinces with 0 active announcements are skipped to avoid unnecessary requests.
        """
        logger.info("Ana sayfa taranıyor: %s", listing_url)
        resp = self._fetch(listing_url)
        soup = BeautifulSoup(resp.text, "html.parser")

        provinces: List[Tuple[str, str]] = []
        seen_ids = set()

        # Primary source: <select id="city-dropdown"> options
        dropdown = soup.find("select", id="city-dropdown")
        if dropdown:
            for opt in dropdown.find_all("option"):
                city_name = (opt.get("value") or "").strip()
                city_id = (opt.get("data-id") or "").strip()
                label = " ".join(opt.get_text(" ", strip=True).split())
                if not city_name or not city_id or city_id in seen_ids:
                    continue

                # Skip provinces without an announcement count like "Adana (3)"
                count_match = re.search(r"\((\d+)\)", label)
                if not count_match or int(count_match.group(1)) <= 0:
                    continue

                seen_ids.add(city_id)
                url = f"{listing_url}?idId={quote(city_id)}&il={quote(city_name)}"
                provinces.append((city_name, url))

        # Fallback: SVG map <g data-iladi="..." data-count="...">
        if not provinces:
            svg_map = soup.find(id="svg-turkiye-haritasi")
            if svg_map:
                for g in svg_map.find_all("g", attrs={"data-iladi": True}):
                    city_id = (g.get("id") or "").strip()
                    city_name = (g.get("data-iladi") or "").strip()
                    count_str = (g.get("data-count") or "").strip()
                    if not city_id or not city_name or city_id in seen_ids:
                        continue
                    if not count_str.isdigit() or int(count_str) <= 0:
                        continue
                    seen_ids.add(city_id)
                    url = f"{listing_url}?idId={quote(city_id)}&il={quote(city_name)}"
                    provinces.append((city_name, url))

        # Optional filter via TARGET_CITIES env var (e.g. "adana,ankara")
        raw_targets = os.getenv("TARGET_CITIES", "").strip()
        if raw_targets:
            allowed = {slugify_tr(c, max_len=40) for c in raw_targets.split(",") if c.strip()}
            provinces = [
                (name, url)
                for name, url in provinces
                if slugify_tr(name, max_len=40) in allowed
            ]
            logger.info("TARGET_CITIES filtresi uygulandı: %s (%d il)", raw_targets, len(provinces))
        else:
            logger.info("Aktif ilanı bulunan toplam %d il bulundu.", len(provinces))
        return provinces

    def fetch_memur_province_links(self) -> List[Tuple[str, str]]:
        """Fetch active (province_name, province_url) pairs for Kamu Memur Alım İlanları."""
        return self.fetch_province_links(listing_url=MEMUR_LISTING_URL)

    def parse_memur_province_page(self, province_name: str, url: str) -> List[Dict]:
        """Parse a Kamu Memur Alım İlanları province page."""
        return self.parse_province_page(
            province_name,
            url,
            referer=MEMUR_LISTING_URL,
            ilan_turu="memur",
        )

    def parse_province_page(
        self,
        province_name: str,
        url: str,
        referer: str = LISTING_URL,
        ilan_turu: str = "isci",
    ) -> List[Dict]:
        """
        Fetch a province page and parse all <tr class="clickable-row"> rows.
        Columns:
          td[0]: İlanın Son Tarihi (e.g. "22.12.2026 18:00 (bugün sona eriyor)")
          td[1]: İlanın Başlığı / Kurum Adı
          td[2]: PDF link (<a class="file-link-tag" href="/medya/...">)
        """
        logger.info("[%s] İl taranıyor: %s (%s)", ilan_turu, province_name, url)
        resp = self._fetch(url, referer=referer)
        soup = BeautifulSoup(resp.text, "html.parser")

        items: List[Dict] = []
        seen_hashes = set()

        for tr in soup.select("tr.clickable-row"):
            file_url = (tr.get("data-file-url") or "").strip()
            link_tag = tr.select_one("a.file-link-tag[href]")
            if not file_url and link_tag:
                file_url = (link_tag.get("href") or "").strip()

            if not file_url:
                continue

            pdf_url = urljoin(BASE_URL, file_url)
            # Keep isci hashes identical to existing DB rows; namespace memur to prevent cross-category collision
            hash_input = pdf_url if ilan_turu == "isci" else f"{ilan_turu}:{pdf_url}"
            pdf_hash = compute_url_hash(hash_input)
            if pdf_hash in seen_hashes:
                continue
            seen_hashes.add(pdf_hash)

            tds = tr.find_all("td")
            son_basvuru: Optional[str] = None
            baslik: str = ""

            if len(tds) >= 1:
                # Remove <span class="sonGunStyle">(bugün sona eriyor)</span> before reading date
                date_td = tds[0]
                for badge in date_td.select(".sonGunStyle"):
                    badge.decompose()
                raw_date = " ".join(date_td.get_text(" ", strip=True).split())
                son_basvuru = raw_date[:50] if raw_date else None

            if len(tds) >= 2:
                baslik = " ".join(tds[1].get_text(" ", strip=True).split())

            if not baslik and link_tag:
                baslik = (link_tag.get("aria-label") or "").replace(" - PDF dosyasını aç", "").strip()

            if not baslik:
                baslik = (
                    "İŞKUR Kamu Memur Alım İlanı"
                    if ilan_turu == "memur"
                    else "İŞKUR Kurumdışı Kamu İşçi Alım İlanı"
                )

            items.append(
                {
                    "ilan_turu": ilan_turu,
                    "il": province_name,
                    "ilce": None,
                    "kurum_adi": baslik[:500],
                    "baslik": baslik,
                    "yayin_tarihi": None,
                    "son_basvuru_tarihi": son_basvuru,
                    "pdf_url": pdf_url,
                    "pdf_url_hash": pdf_hash,
                }
            )

        logger.info("%s ili için %d ilan ayrıştırıldı.", province_name, len(items))
        return items

    def download_pdf(self, ilan: Dict, referer: Optional[str] = None) -> str:
        """
        Download a PDF file into /app/downloads/<il>/<safe_name>_<hash8>.pdf
        and return the saved absolute path as string.
        """
        il_slug = slugify_tr(ilan["il"], max_len=40)
        base_name = slugify_tr(ilan.get("kurum_adi") or ilan.get("baslik") or "ilan", max_len=60)
        short_hash = ilan["pdf_url_hash"][:8]

        if ilan.get("ilan_turu") == "memur":
            target_dir = DOWNLOAD_DIR / "memur" / il_slug
        else:
            target_dir = DOWNLOAD_DIR / il_slug
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = (target_dir / f"{base_name}_{short_hash}.pdf").resolve()

        # Path traversal guard: ensure resolved path stays inside DOWNLOAD_DIR
        if not target_path.is_relative_to(DOWNLOAD_DIR.resolve()):
            raise ValueError(f"Geçersiz indirme dosya yolu reddedildi: {target_path}")

        if target_path.exists() and target_path.stat().st_size > 0:
            logger.debug("PDF zaten diskte mevcut: %s", target_path)
            return str(target_path)

        pdf_url = ilan["pdf_url"]
        _validate_iskur_url(pdf_url)
        logger.info("PDF indiriliyor: %s -> %s", pdf_url, target_path)

        tmp_path = target_path.with_suffix(".pdf.part")
        total_bytes = 0
        headers = self._session_headers(referer=referer or LISTING_URL)
        try:
            with self.client.stream("GET", pdf_url, headers=headers) as resp:
                resp.raise_for_status()
                with open(tmp_path, "wb") as f:
                    first_chunk = True
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        if first_chunk:
                            if not chunk.lstrip().startswith(b"%PDF"):
                                raise ValueError(f"İndirilen dosya geçerli bir PDF değil: {pdf_url}")
                            first_chunk = False
                        total_bytes += len(chunk)
                        if total_bytes > MAX_PDF_BYTES:
                            raise ValueError(f"PDF boyut sınırı ({MAX_PDF_BYTES} byte) aşıldı: {pdf_url}")
                        f.write(chunk)
            tmp_path.replace(target_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        logger.info("PDF kaydedildi: %s (%d byte)", target_path, total_bytes)
        return str(target_path)

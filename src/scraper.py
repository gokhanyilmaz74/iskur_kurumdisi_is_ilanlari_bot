from contextlib import contextmanager
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.domain import compute_url_hash, slugify_city, slugify_tr

logger = logging.getLogger(__name__)

BASE_URL = "https://www.iskur.gov.tr"
LISTING_URL = "https://www.iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/"
MEMUR_LISTING_URL = "https://www.iskur.gov.tr/ilanlar/kamu-memur-alim-ilanlari/"

DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "/app/downloads"))
_INITIAL_DOWNLOAD_DIR = DOWNLOAD_DIR

MAX_PDF_BYTES = int(os.getenv("MAX_PDF_BYTES", str(25 * 1024 * 1024)))
_INITIAL_MAX_PDF_BYTES = MAX_PDF_BYTES
MAX_HTML_BYTES = 10 * 1024 * 1024

ALLOWED_HOSTS = ("iskur.gov.tr",)
TRANSIENT_HTTP_STATUSES = (429, 500, 502, 503, 504)
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
MAX_REDIRECT_HOPS = 5

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
]


def get_download_dir() -> Path:
    """Return active download directory, honoring both module overrides and runtime env."""
    if DOWNLOAD_DIR != _INITIAL_DOWNLOAD_DIR:
        return Path(DOWNLOAD_DIR)
    return Path(os.getenv("DOWNLOAD_DIR", "/app/downloads"))


def get_max_pdf_bytes() -> int:
    """Return active max PDF byte cap, honoring both module overrides and runtime env."""
    default_cap = 25 * 1024 * 1024
    if MAX_PDF_BYTES != _INITIAL_MAX_PDF_BYTES:
        val = int(MAX_PDF_BYTES)
    else:
        raw = os.getenv("MAX_PDF_BYTES", str(default_cap))
        try:
            val = int(raw)
        except (TypeError, ValueError):
            logger.warning("Geçersiz MAX_PDF_BYTES değeri (%r); varsayılan kullanılıyor.", raw)
            return default_cap
    if val <= 0:
        logger.warning("MAX_PDF_BYTES pozitif olmalıdır (alınan: %d); varsayılan kullanılıyor.", val)
        return default_cap
    return val


def polite_sleep(min_s: float = 2.0, max_s: float = 5.0) -> None:
    delay = random.uniform(min_s, max_s)
    logger.debug("Rate limit beklemesi: %.2f sn", delay)
    time.sleep(delay)


def _get_header(headers: object, name: str) -> str:
    """Case-insensitive header lookup compatible with httpx.Headers and plain dicts."""
    if not headers:
        return ""
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val)
        lower_name = name.lower()
        for k, v in headers.items():
            if str(k).lower() == lower_name:
                return str(v)
    return ""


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


class _TransientHttpError(Exception):
    """Raised for transient HTTP status codes (429, 5xx) that should be retried."""

    def __init__(self, status_code: int, url: str) -> None:
        super().__init__(f"Geçici HTTP {status_code}: {url}")
        self.status_code = status_code
        self.url = url


def _is_waf_html(content_type: str, text_snippet: str) -> bool:
    if "text/html" not in content_type.lower():
        return False
    lowered = text_snippet.lower()
    return "request rejected" in lowered or "the service is unavailable" in lowered


class IskurScraper:
    """Scraper for İŞKUR Kurumdışı Kamu İşçi & Kamu Memur Alım İlanları."""

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout
        # Use a single consistent User-Agent per session (rotating per request triggers WAF)
        self.user_agent = random.choice(USER_AGENTS)
        self.client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=False,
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

    def _resolve_next_redirect(self, current_url: str, resp: httpx.Response) -> str:
        location = _get_header(resp.headers, "location").strip()
        if not location:
            raise ValueError(f"Yönlendirme Location başlığı eksik ({resp.status_code}): {current_url}")
        next_url = urljoin(current_url, location)
        _validate_iskur_url(next_url)
        return next_url

    def _request_with_safe_redirects(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        stream: bool = False,
    ):
        """
        Execute an HTTP request with follow_redirects=False, validating every
        3xx Location target via _validate_iskur_url before following (max 5 hops).
        """
        _validate_iskur_url(url)

        if stream:
            @contextmanager
            def _stream_ctx() -> Iterator[httpx.Response]:
                current_url = url
                for _ in range(MAX_REDIRECT_HOPS + 1):
                    with self.client.stream(method, current_url, headers=headers) as resp:
                        if resp.status_code in REDIRECT_STATUSES:
                            current_url = self._resolve_next_redirect(current_url, resp)
                            continue
                        yield resp
                        return
                raise ValueError(f"Çok fazla yönlendirme (>{MAX_REDIRECT_HOPS}): {url}")

            return _stream_ctx()

        current_url = url
        for _ in range(MAX_REDIRECT_HOPS + 1):
            if method.upper() == "GET":
                resp = self.client.get(current_url, headers=headers)
            elif method.upper() == "POST":
                resp = self.client.post(current_url, headers=headers)
            else:
                raise ValueError(f"Desteklenmeyen HTTP metodu: {method}")

            if resp.status_code in REDIRECT_STATUSES:
                current_url = self._resolve_next_redirect(current_url, resp)
                continue
            return resp
        raise ValueError(f"Çok fazla yönlendirme (>{MAX_REDIRECT_HOPS}): {url}")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=20),
        retry=retry_if_exception_type((httpx.RequestError, _TransientHttpError)),
        reraise=True,
    )
    def _fetch(self, url: str, referer: Optional[str] = None) -> httpx.Response:
        headers = self._session_headers(referer=referer)
        resp = self._request_with_safe_redirects("GET", url, headers=headers, stream=False)
        if resp.status_code in TRANSIENT_HTTP_STATUSES:
            logger.warning("Geçici HTTP %s hatası: %s — yeniden denenecek", resp.status_code, url)
            raise _TransientHttpError(resp.status_code, url)
        resp.raise_for_status()

        if max(len(resp.content), len(resp.text.encode("utf-8", errors="ignore"))) > MAX_HTML_BYTES:
            raise ValueError(f"HTML yanıt boyutu sınırı ({MAX_HTML_BYTES} byte) aşıldı: {url}")

        # Detect F5/WAF rejection or outage pages that return HTTP 200
        content_type = _get_header(resp.headers, "content-type")
        if _is_waf_html(content_type, resp.text[:2000]):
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
            allowed = {
                slug
                for c in raw_targets.split(",")
                if c.strip() and (slug := slugify_city(c, max_len=40)) is not None
            }
            provinces = [
                (name, url)
                for name, url in provinces
                if (p_slug := slugify_city(name, max_len=40)) is not None and p_slug in allowed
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
            try:
                _validate_iskur_url(pdf_url)
            except ValueError as exc:
                logger.warning("Geçersiz PDF URL'si atlandı (%s): %s", province_name, exc)
                continue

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

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=20),
        retry=retry_if_exception_type((httpx.RequestError, _TransientHttpError)),
        reraise=True,
    )
    def _stream_pdf_to_disk(
        self,
        pdf_url: str,
        headers: Dict[str, str],
        tmp_path: Path,
        max_pdf_bytes: int,
    ) -> int:
        if max_pdf_bytes <= 0:
            raise ValueError(f"Geçersiz PDF boyut sınırı: {max_pdf_bytes}")

        total_bytes = 0
        try:
            with self._request_with_safe_redirects("GET", pdf_url, headers=headers, stream=True) as resp:
                if resp.status_code in TRANSIENT_HTTP_STATUSES:
                    logger.warning("PDF geçici HTTP %s hatası: %s — yeniden denenecek", resp.status_code, pdf_url)
                    raise _TransientHttpError(resp.status_code, pdf_url)
                resp.raise_for_status()

                content_type = _get_header(resp.headers, "content-type")
                is_html = "text/html" in content_type.lower()
                header_buf = bytearray()
                header_checked = False

                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        total_bytes += len(chunk)
                        if total_bytes > max_pdf_bytes:
                            raise ValueError(f"PDF boyut sınırı ({max_pdf_bytes} byte) aşıldı: {pdf_url}")

                        if not header_checked:
                            header_buf.extend(chunk)
                            stripped = bytes(header_buf).lstrip()
                            if not stripped:
                                continue
                            if stripped.startswith(b"%PDF"):
                                header_checked = True
                                f.write(header_buf)
                                header_buf.clear()
                                continue
                            if len(stripped) < 4 and b"%PDF".startswith(stripped):
                                continue

                            snippet = bytes(header_buf[:2000]).decode("utf-8", errors="ignore").lower()
                            if "request rejected" in snippet or "the service is unavailable" in snippet:
                                raise WafBlockedError(
                                    f"İŞKUR WAF/sunucu engeli veya geçici kesinti tespit edildi: {pdf_url}"
                                )
                            if is_html and len(header_buf) < 2000:
                                continue
                            raise ValueError(f"İndirilen dosya geçerli bir PDF değil: {pdf_url}")

                        f.write(chunk)

                    if total_bytes == 0:
                        raise ValueError(f"İndirilen PDF dosyası boş: {pdf_url}")
                    if not header_checked:
                        snippet = bytes(header_buf[:2000]).decode("utf-8", errors="ignore").lower()
                        if "request rejected" in snippet or "the service is unavailable" in snippet:
                            raise WafBlockedError(
                                f"İŞKUR WAF/sunucu engeli veya geçici kesinti tespit edildi: {pdf_url}"
                            )
                        raise ValueError(f"İndirilen dosya geçerli bir PDF değil: {pdf_url}")
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return total_bytes

    def download_pdf(self, ilan: Dict, referer: Optional[str] = None) -> str:
        """
        Download a PDF file into /app/downloads/<il>/<safe_name>_<hash8>.pdf
        (or /app/downloads/memur/<il>/ for memur) and return the saved path as string.
        """
        download_dir = get_download_dir()
        max_pdf_bytes = get_max_pdf_bytes()

        il_slug = slugify_tr(ilan["il"], max_len=40)
        base_name = slugify_tr(ilan.get("kurum_adi") or ilan.get("baslik") or "ilan", max_len=60)
        short_hash = ilan["pdf_url_hash"][:8]

        if ilan.get("ilan_turu") == "memur":
            target_dir = download_dir / "memur" / il_slug
        else:
            target_dir = download_dir / il_slug
        target_path = (target_dir / f"{base_name}_{short_hash}.pdf").resolve()

        # Path traversal guard: ensure resolved path stays inside download_dir before creating dirs
        if not target_path.is_relative_to(download_dir.resolve()):
            raise ValueError(f"Geçersiz indirme dosya yolu reddedildi: {target_path}")

        target_dir.mkdir(parents=True, exist_ok=True)

        if target_path.exists() and target_path.stat().st_size > 0:
            logger.debug("PDF zaten diskte mevcut: %s", target_path)
            return str(target_path)

        pdf_url = ilan["pdf_url"]
        _validate_iskur_url(pdf_url)
        logger.info("PDF indiriliyor: %s -> %s", pdf_url, target_path)

        effective_referer = referer or (
            MEMUR_LISTING_URL if ilan.get("ilan_turu") == "memur" else LISTING_URL
        )
        headers = self._session_headers(referer=effective_referer)
        tmp_path = target_path.with_suffix(".pdf.part")

        total_bytes = self._stream_pdf_to_disk(
            pdf_url=pdf_url,
            headers=headers,
            tmp_path=tmp_path,
            max_pdf_bytes=max_pdf_bytes,
        )
        tmp_path.replace(target_path)

        logger.info("PDF kaydedildi: %s (%d byte)", target_path, total_bytes)
        return str(target_path)

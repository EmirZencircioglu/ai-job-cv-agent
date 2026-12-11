"""SerpApi Google Arama (`engine=google`, `gl=tr`, `tbs=qdr:d3`) ile LinkedIn & Kariyer.net taze ilan tarama modülü.

Google for Jobs Türkiye'de (`gl=tr`) desteklenmediği için doğrudan Google Türkiye
(`google.com.tr`) organik indeksinden son 3 günün (`tbs=qdr:d3`) LinkedIn (`/jobs/view/`)
ve Kariyer.net (`/is-ilani/`) ilanlarını bulut IP engeline takılmadan çeker.

Ücretsiz katman: aylık 250 arama (kredi kartı gerektirmez, her ay yenilenir).
Varsayılan koruma: en fazla 2.5–3 saatte bir ve günde maksimum 7 arama (~210/ay <= 250/ay).
"""
from __future__ import annotations

import logging
import os
import re
import time
import urllib.parse
from datetime import date

import httpx

from app.models import Job
from app.progress import ProgressFn, noop

log = logging.getLogger(__name__)

SERPAPI_URL = "https://serpapi.com/search.json"

LINKEDIN_JOB_RE = re.compile(r"linkedin\.com/jobs/view/[^\"<>?\s]*?(\d{8,12})", re.I)
KARIYER_JOB_RE = re.compile(r"kariyer\.net(/is-ilani/[^?#\s\"'<>]+-(\d{6,10}))", re.I)

OLD_TEXT_RE = re.compile(
    r"\b("
    r"\d+\s+(?:week|weeks|month|months|year|years)\s+ago|"
    r"[4-9]\s+days?\s+ago|"
    r"[123]\d\s+days?\s+ago|"
    r"\d+\s+(?:hafta|ay|yıl)\s+önce|"
    r"[4-9]\s+gün\s+önce|"
    r"[123]\d\s+gün\s+önce"
    r")\b",
    re.I,
)

DEFAULT_QUERIES = [
    'site:linkedin.com/jobs/view (finans OR finance OR yatırım OR investment) (stajyer OR intern) istanbul',
    'site:linkedin.com/jobs/view ("veri analizi" OR "data analyst" OR "business intelligence" OR python) (stajyer OR intern) istanbul',
    'site:linkedin.com/jobs/view (hazine OR treasury OR portföy OR portfolio OR bankacılık OR risk) (stajyer OR intern) istanbul',
    'site:kariyer.net/is-ilani (finans OR yatırım OR portföy OR "veri analizi" OR hazine) stajyer istanbul',
]

_query_cursor = 0
_last_run_at = 0.0
_cooldown_until = 0.0
_last_issue_notified_at = 0.0
_usage_day: date | None = None
_daily_used = 0
_last_diag = "henüz taranmadı"


def _api_key() -> str:
    return (os.getenv("SERPAPI_API_KEY") or "").strip()


def is_configured() -> bool:
    return bool(_api_key())


def _sync_day() -> None:
    global _usage_day, _daily_used
    today = date.today()
    if _usage_day != today:
        _usage_day = today
        _daily_used = 0


def last_status_summary() -> str:
    if not is_configured():
        return "anahtar yok"
    _sync_day()
    return f"{_last_diag} (bugün {_daily_used} istek)"


def usage_summary(daily_limit: int = 7) -> str:
    if not is_configured():
        return "Pasif (SERPAPI_API_KEY tanımlı değil)"
    _sync_day()
    return f"Aktif · Bugün {_daily_used}/{daily_limit} arama ({_last_diag})"


def _next_query(queries: list[str]) -> str:
    global _query_cursor
    pool = queries or DEFAULT_QUERIES
    q = pool[_query_cursor % len(pool)]
    _query_cursor = (_query_cursor + 1) % len(pool)
    return q


def _check_freshness(date_str: str, title: str, snippet: str, max_days: int) -> tuple[bool, str]:
    """Sonucun son `max_days` (3 gün) içinde olup olmadığını doğrular."""
    combined = f"{date_str} {title} {snippet}"
    if OLD_TEXT_RE.search(combined):
        return False, ""

    today = date.today()
    for dm in re.finditer(r"\b(\d{2})\.(\d{2})\.(\d{4})\b", combined):
        try:
            d = date(int(dm.group(3)), int(dm.group(2)), int(dm.group(1)))
            diff = (today - d).days
            if 0 <= diff <= 365:
                if diff > max_days:
                    return False, ""
                return True, f"Bugün ({dm.group(0)})" if diff == 0 else f"{diff} gün önce ({dm.group(0)})"
        except ValueError:
            continue

    label = (date_str or "").strip() or f"Son {max_days} gün içinde"
    return True, label


def _parse_linkedin_title(raw_title: str) -> tuple[str, str]:
    clean = re.sub(r"\s*[-|]\s*LinkedIn.*$", "", raw_title or "", flags=re.I).strip()
    m = re.match(r"^(.+?)\s+hiring\s+(.+?)(?:\s+in\s+.+)?$", clean, re.I)
    if m:
        return m.group(2).strip(), m.group(1).strip()
    m_tr = re.match(r"^(.+?),\s+(.+?)\s+pozisyonu\s+için\s+işe\s+alım", clean, re.I)
    if m_tr:
        return m_tr.group(2).strip(), m_tr.group(1).strip()
    parts = [p.strip() for p in re.split(r"\s+[-–|]\s+", clean) if p.strip()]
    if len(parts) >= 2:
        return parts[0], parts[1]
    return clean, "LinkedIn İlanı"


def _parse_kariyer_title(raw_title: str, snippet: str) -> tuple[str, str]:
    m = re.search(r"Kariyer\.net'teki\s+(.+?)\s+firmasına\s+ait\s+(.+?)\s+iş\s+ilanını", snippet or "", re.I)
    if m:
        return m.group(2).strip(), m.group(1).strip()
    clean = re.sub(r"\s*[-|]\s*Kariyer\.net.*$", "", raw_title or "", flags=re.I).strip()
    clean = re.sub(r"\s*[-|]\s*\d{2}\.\d{2}\.\d{4}.*$", "", clean).strip()
    clean = re.sub(r"\s+İş\s+İlanı.*$", "", clean, flags=re.I).strip()
    m2 = re.match(
        r"^(.+?)\s+((?:Uzun Dönem\s+|Üniversite\s+|Zorunlu\s+)?(?:[\wÇĞİÖŞÜçğıöşü]+\s+){0,2}Stajyer[i]?.*)$",
        clean,
        re.I,
    )
    if m2:
        return m2.group(2).strip(), m2.group(1).strip()
    return clean, "Kariyer.net İlanı"


def _parse_organic(item: dict, max_days: int) -> Job | None:
    link = urllib.parse.unquote(str(item.get("link") or "").strip())
    if not link:
        return None
    raw_title = str(item.get("title") or "").strip()
    snippet = re.sub(r"\s+", " ", str(item.get("snippet") or "")).strip()
    date_str = str(item.get("date") or "").strip()

    is_fresh, posted_label = _check_freshness(date_str, raw_title, snippet, max_days)
    if not is_fresh:
        return None

    extra: dict[str, str] = {
        "Yayınlanma": posted_label,
        "Keşif Kanalı": "SerpApi Google TR",
        "_require_intern": "1",
    }
    if len(snippet) >= 80:
        extra["_api_enriched"] = "1"

    m_li = LINKEDIN_JOB_RE.search(link)
    if m_li:
        jid = m_li.group(1)
        title, company = _parse_linkedin_title(raw_title)
        if not title:
            return None
        return Job(
            source="LinkedIn",
            native_id=jid,
            title=title,
            company=company,
            location="Istanbul, Turkey",
            url=f"https://www.linkedin.com/jobs/view/{jid}",
            description=snippet or f"{title} — {company} (Istanbul, Turkey)",
            posted=posted_label,
            extra=extra,
        )

    m_kn = KARIYER_JOB_RE.search(link)
    if m_kn:
        path_part, jid = m_kn.group(1), m_kn.group(2)
        title, company = _parse_kariyer_title(raw_title, snippet)
        if not title:
            return None
        return Job(
            source="Kariyer.net",
            native_id=jid,
            title=title,
            company=company,
            location="İstanbul",
            url=f"https://www.kariyer.net{path_part}",
            description=snippet or f"{title} — {company} (İstanbul)",
            posted=posted_label,
            extra=extra,
        )

    return None


def search(
    client: httpx.Client,
    queries: list[str] | None = None,
    location: str = "Istanbul,Turkey",
    days: int = 3,
    daily_limit: int = 7,
    min_interval_minutes: int = 180,
    on_issue: ProgressFn = noop,
) -> list[Job]:
    """SerpApi Google Türkiye araması (`tbs=qdr:d3`) üzerinden son 3 günün staj ilanlarını çeker."""
    global _last_run_at, _cooldown_until, _last_issue_notified_at, _daily_used, _last_diag

    key = _api_key()
    if not key:
        _last_diag = "anahtar yok"
        return []

    _sync_day()
    now = time.time()

    if now < _cooldown_until:
        rem = int((_cooldown_until - now) / 60)
        _last_diag = f"soğumada ({rem} dk)"
        return []

    if _daily_used >= daily_limit:
        _last_diag = f"günlük tavan ({_daily_used}/{daily_limit})"
        log.info("SerpApi günlük kota tavanına ulaştı (%d/%d); yarın devam edecek.", _daily_used, daily_limit)
        return []

    if _last_run_at and (now - _last_run_at) < (min_interval_minutes * 60):
        log.debug("SerpApi %d dk aralığı içinde; bu tur atlandı.", min_interval_minutes)
        return []

    query = _next_query(queries or DEFAULT_QUERIES)
    tbs = "qdr:d" if days <= 1 else (f"qdr:d{days}" if days <= 6 else "qdr:w")
    params = {
        "engine": "google",
        "google_domain": "google.com.tr",
        "q": query,
        "gl": "tr",
        "hl": "tr",
        "tbs": tbs,
        "num": 20,
        "api_key": key,
    }

    try:
        r = client.get(SERPAPI_URL, params=params, timeout=25.0)
    except httpx.HTTPError as e:
        _last_diag = "bağlantı hatası"
        log.warning("SerpApi bağlantı hatası: %s", e)
        return []

    if r.status_code in (401, 403):
        _last_diag = f"yetki hatası ({r.status_code})"
        _cooldown_until = now + 21600
        if now - _last_issue_notified_at >= 43200:
            _last_issue_notified_at = now
            on_issue("⚠️ SerpApi anahtarı geçersiz (401/403). Render ortam değişkenlerindeki SERPAPI_API_KEY değerini kontrol et.")
        return []

    if r.status_code == 429:
        _last_diag = "kota sınırı (429)"
        _cooldown_until = now + 21600
        log.warning("SerpApi aylık/hız kota sınırına ulaştı (429); 6 saat dinlenmeye alındı.")
        if now - _last_issue_notified_at >= 43200:
            _last_issue_notified_at = now
            on_issue("⚠️ SerpApi aylık kota sınırına ulaştı; 6 saat sonra tekrar denenecek.")
        return []

    if r.status_code >= 400:
        err_detail = ""
        try:
            err_detail = str(r.json().get("error") or "")
        except ValueError:
            err_detail = r.text[:120]
        _last_diag = f"HTTP {r.status_code}" + (f": {err_detail[:60]}" if err_detail else "")
        log.warning("SerpApi beklenmeyen yanıt (%d): %s", r.status_code, err_detail or r.text[:200])
        return []

    try:
        data = r.json()
    except ValueError:
        _last_diag = "geçersiz JSON"
        return []

    if data.get("error"):
        err_msg = str(data["error"])
        if "no results" in err_msg.lower() or "hasn't returned any results" in err_msg.lower():
            _last_run_at = now
            _daily_used += 1
            _last_diag = "200 (0 ilan)"
            log.info("SerpApi Google TR ('%s'): son %d günde eşleşen ilan yok.", query, days)
            return []
        _last_diag = f"API hatası: {err_msg[:50]}"
        if "run out of searches" in err_msg.lower() or "limit" in err_msg.lower():
            _cooldown_until = now + 21600
        log.warning("SerpApi hata mesajı: %s", err_msg)
        return []

    _last_run_at = now
    _daily_used += 1

    raw_results = data.get("organic_results") or []
    jobs: dict[str, Job] = {}
    for item in raw_results:
        job = _parse_organic(item, max_days=days)
        if job and job.id not in jobs:
            jobs[job.id] = job

    _last_diag = f"200 ({len(jobs)} ilan / {len(raw_results)} sonuç)"
    log.info(
        "SerpApi Google TR ('%s', bugün %d/%d): %d sonuçtan %d taze ilan ayrıştırıldı",
        query,
        _daily_used,
        daily_limit,
        len(raw_results),
        len(jobs),
    )
    return list(jobs.values())

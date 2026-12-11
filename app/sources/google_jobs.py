"""SerpApi Google Jobs (`engine=google_jobs`) ile tüm platformlardaki İstanbul staj ilanlarını tarama modülü.

Ücretsiz katman: aylık 250 arama (kredi kartı gerektirmez, her ay yenilenir).
Tek sorguda LinkedIn, Kariyer.net, Indeed, Glassdoor ve şirket kariyer sayfalarındaki
son 3 günün ilanlarını tam açıklaması ve gerçek yayınlanma tarihiyle birlikte döndürür.
Varsayılan koruma: en fazla 3 saatte bir ve günde maksimum 7 arama (~210/ay <= 250/ay).
"""
from __future__ import annotations

import hashlib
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

DEFAULT_QUERIES = [
    "finans stajyer istanbul",
    "data analyst intern istanbul",
    "yatırım portföy hazine stajyer istanbul",
    "bankacılık risk denetim stajyer istanbul",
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


def _check_posted_at(posted_at: str, max_days: int) -> tuple[bool, str]:
    """Google Jobs `posted_at` metnini ('3 saat önce', '2 days ago') doğrular."""
    text = (posted_at or "").strip()
    if not text:
        return True, f"Son {max_days} gün içinde"

    low = text.lower()
    if any(w in low for w in ("week", "hafta", "month", "ay", "year", "yıl")):
        return False, ""

    m_day = re.search(r"(\d+)\s*(?:day|days|gün)", low)
    if m_day:
        days_ago = int(m_day.group(1))
        if days_ago > max_days:
            return False, ""
    return True, text


def _pick_canonical_link(item: dict) -> tuple[str, str, str]:
    """Başvuru seçeneklerinden LinkedIn veya Kariyer.net varsa kanonik kaynak/ID üretir."""
    options = item.get("apply_options") or []
    candidate_urls: list[str] = []
    for opt in options:
        if isinstance(opt, dict) and opt.get("link"):
            candidate_urls.append(urllib.parse.unquote(str(opt["link"]).strip()))
    if item.get("share_link"):
        candidate_urls.append(urllib.parse.unquote(str(item["share_link"]).strip()))
    for rel in item.get("related_links") or []:
        if isinstance(rel, dict) and rel.get("link"):
            candidate_urls.append(urllib.parse.unquote(str(rel["link"]).strip()))

    for u in candidate_urls:
        m_li = LINKEDIN_JOB_RE.search(u)
        if m_li:
            jid = m_li.group(1)
            return "LinkedIn", jid, f"https://www.linkedin.com/jobs/view/{jid}"

    for u in candidate_urls:
        m_kn = KARIYER_JOB_RE.search(u)
        if m_kn:
            path_part, jid = m_kn.group(1), m_kn.group(2)
            return "Kariyer.net", jid, f"https://www.kariyer.net{path_part}"

    best_url = next((u for u in candidate_urls if u.startswith("http")), "")
    raw_id = str(item.get("job_id") or f"{item.get('title', '')}|{item.get('company_name', '')}|{best_url}")
    nid = hashlib.sha1(raw_id.encode("utf-8")).hexdigest()[:12]
    return "Google Jobs", nid, best_url


def _parse_job(item: dict, max_days: int) -> Job | None:
    title = str(item.get("title") or "").strip()
    company = str(item.get("company_name") or "").strip()
    if not title or not company:
        return None

    ext = item.get("detected_extensions") or {}
    posted_at = str(ext.get("posted_at") or "").strip()
    is_fresh, posted_label = _check_posted_at(posted_at, max_days)
    if not is_fresh:
        return None

    source, native_id, url = _pick_canonical_link(item)
    if not url:
        return None

    location = str(item.get("location") or "Istanbul, Turkey").strip()
    description = str(item.get("description") or "").strip()

    extra: dict[str, str] = {
        "Yayınlanma": posted_label,
        "Keşif Kanalı": str(item.get("via") or "Google Jobs").strip(),
        "_api_enriched": "1",
        "_require_intern": "1",
    }
    if ext.get("schedule_type"):
        extra["Çalışma Tipi"] = str(ext["schedule_type"]).strip()
    if ext.get("work_from_home"):
        extra["Çalışma Modeli"] = "Uzaktan / Hibrit"

    return Job(
        source=source,
        native_id=native_id,
        title=title,
        company=company,
        location=location,
        url=url,
        description=description or f"{title} — {company} ({location})",
        posted=posted_label,
        extra=extra,
    )


def search(
    client: httpx.Client,
    queries: list[str] | None = None,
    location: str = "Istanbul, Turkey",
    days: int = 3,
    daily_limit: int = 7,
    min_interval_minutes: int = 180,
    on_issue: ProgressFn = noop,
) -> list[Job]:
    """SerpApi Google Jobs üzerinden son 3 günün İstanbul staj ilanlarını çeker."""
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
        log.info("Google Jobs günlük kota tavanına ulaştı (%d/%d); yarın devam edecek.", _daily_used, daily_limit)
        return []

    if _last_run_at and (now - _last_run_at) < (min_interval_minutes * 60):
        log.debug("Google Jobs %d dk aralığı içinde; bu tur atlandı.", min_interval_minutes)
        return []

    query = _next_query(queries or DEFAULT_QUERIES)
    params = {
        "engine": "google_jobs",
        "q": query,
        "location": location,
        "hl": "tr",
        "gl": "tr",
        "api_key": key,
    }

    try:
        r = client.get(SERPAPI_URL, params=params, timeout=25.0)
    except httpx.HTTPError as e:
        _last_diag = "bağlantı hatası"
        log.warning("SerpApi Google Jobs bağlantı hatası: %s", e)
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
            on_issue("⚠️ SerpApi Google Jobs aylık kota sınırına ulaştı; 6 saat sonra tekrar denenecek.")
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
            log.info("Google Jobs ('%s'): son %d günde eşleşen ilan yok.", query, days)
            return []
        _last_diag = f"API hatası: {err_msg[:40]}"
        if "run out of searches" in err_msg.lower() or "limit" in err_msg.lower():
            _cooldown_until = now + 21600
        log.warning("SerpApi hata mesajı: %s", err_msg)
        return []

    _last_run_at = now
    _daily_used += 1

    raw_jobs = data.get("jobs_results") or []
    jobs: dict[str, Job] = {}
    for item in raw_jobs:
        job = _parse_job(item, max_days=days)
        if job and job.id not in jobs:
            jobs[job.id] = job

    _last_diag = f"200 ({len(jobs)} ilan / {len(raw_jobs)} sonuç)"
    log.info(
        "Google Jobs ('%s', bugün %d/%d): %d sonuçtan %d taze ilan ayrıştırıldı",
        query,
        _daily_used,
        daily_limit,
        len(raw_jobs),
        len(jobs),
    )
    return list(jobs.values())

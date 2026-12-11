"""Tavily Search REST API ile bulut IP engeline takılmadan LinkedIn & Kariyer.net staj ilanı tarama modülü.

Ücretsiz katman: aylık 1.000 kredi (kredi kartı gerektirmez, her ay yenilenir).
Her çağrı `search_depth="basic"` ile tam olarak 1 kredi tüketir.
Günlük tavan (varsayılan 30 istek/gün <= 900/ay) ve minimum aralık koruması sayesinde
ücretsiz aylık kotanın aşılması engellenir.
"""
from __future__ import annotations

import logging
import os
import re
import time
import urllib.parse
from datetime import date, datetime

import httpx

from app.models import Job
from app.progress import ProgressFn, noop

log = logging.getLogger(__name__)

TAVILY_SEARCH_URL = "https://api.tavily.com/search"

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
    "site:linkedin.com/jobs/view Istanbul Finans Finance Yatırım Investment Stajyer Intern",
    "site:linkedin.com/jobs/view Istanbul Veri Analizi Data Analyst BI Python Stajyer Intern",
    "site:linkedin.com/jobs/view Istanbul Hazine Treasury Portföy Bankacılık Risk Stajyer Intern",
    "site:kariyer.net/is-ilani Istanbul Finans Yatırım Veri Analizi Stajyer",
]

DEFAULT_DOMAINS = ["linkedin.com", "tr.linkedin.com", "kariyer.net"]

_query_cursor = 0
_last_run_at = 0.0
_cooldown_until = 0.0
_last_issue_notified_at = 0.0
_usage_day: date | None = None
_daily_used = 0
_last_diag = "henüz taranmadı"


def _api_key() -> str:
    return (os.getenv("TAVILY_API_KEY") or "").strip()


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


def usage_summary(daily_limit: int = 30) -> str:
    if not is_configured():
        return "Pasif (TAVILY_API_KEY tanımlı değil)"
    _sync_day()
    return f"Aktif · Bugün {_daily_used}/{daily_limit} kredi ({_last_diag})"


def _next_query(queries: list[str]) -> str:
    global _query_cursor
    pool = queries or DEFAULT_QUERIES
    q = pool[_query_cursor % len(pool)]
    _query_cursor = (_query_cursor + 1) % len(pool)
    return q


def _check_freshness(raw_title: str, content: str, published_date: str, max_days: int) -> tuple[bool, str]:
    """İlanın son `max_days` (varsayılan 3 gün) içinde olup olmadığını kontrol eder."""
    today = date.today()
    if published_date:
        m_iso = re.search(r"(\d{4}-\d{2}-\d{2})", published_date)
        if m_iso:
            try:
                d = datetime.strptime(m_iso.group(1), "%Y-%m-%d").date()
                diff = (today - d).days
                if diff > max_days:
                    return False, ""
                if diff <= 0:
                    return True, f"Bugün ({m_iso.group(1)})"
                if diff == 1:
                    return True, f"Dün ({m_iso.group(1)})"
                return True, f"{diff} gün önce ({m_iso.group(1)})"
            except ValueError:
                pass

    combined = f"{raw_title} {content}"
    if OLD_TEXT_RE.search(combined):
        return False, ""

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

    return True, f"Son {max_days} gün içinde"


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


def _parse_kariyer_title(raw_title: str, content: str) -> tuple[str, str]:
    m = re.search(r"Kariyer\.net'teki\s+(.+?)\s+firmasına\s+ait\s+(.+?)\s+iş\s+ilanını", content or "", re.I)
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


def _parse_result(item: dict, max_days: int) -> Job | None:
    url = urllib.parse.unquote(str(item.get("url") or "").strip())
    if not url:
        return None
    raw_title = str(item.get("title") or "").strip()
    content = re.sub(r"\s+", " ", str(item.get("content") or "")).strip()
    published_date = str(item.get("published_date") or "").strip()

    is_fresh, posted_label = _check_freshness(raw_title, content, published_date, max_days)
    if not is_fresh:
        return None

    extra = {"Yayınlanma": posted_label, "Keşif Kanalı": "Tavily API"}
    if len(content) >= 120:
        extra["_api_enriched"] = "1"
    extra["_require_intern"] = "1"

    m_li = LINKEDIN_JOB_RE.search(url)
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
            description=content,
            posted=posted_label,
            extra=extra,
        )

    m_kn = KARIYER_JOB_RE.search(url)
    if m_kn:
        path_part, jid = m_kn.group(1), m_kn.group(2)
        title, company = _parse_kariyer_title(raw_title, content)
        if not title:
            return None
        return Job(
            source="Kariyer.net",
            native_id=jid,
            title=title,
            company=company,
            location="İstanbul",
            url=f"https://www.kariyer.net{path_part}",
            description=content,
            posted=posted_label,
            extra=extra,
        )

    return None


def search(
    client: httpx.Client,
    queries: list[str] | None = None,
    domains: list[str] | None = None,
    days: int = 3,
    max_results: int = 15,
    daily_limit: int = 30,
    min_interval_minutes: int = 35,
    on_issue: ProgressFn = noop,
) -> list[Job]:
    """Tavily Search REST API ile 1 kredi harcayarak LinkedIn & Kariyer.net staj ilanlarını arar."""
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
        log.info("Tavily günlük kota tavanına ulaştı (%d/%d); yarın devam edecek.", _daily_used, daily_limit)
        return []

    if _last_run_at and (now - _last_run_at) < (min_interval_minutes * 60):
        log.debug("Tavily minimum aralık (%d dk) içinde; bu tur atlandı.", min_interval_minutes)
        return []

    query = _next_query(queries or DEFAULT_QUERIES)
    payload = {
        "query": query,
        "search_depth": "basic",
        "topic": "general",
        "max_results": max(5, min(int(max_results), 20)),
        "time_range": "day" if days <= 1 else "week",
        "include_domains": domains or DEFAULT_DOMAINS,
        "include_answer": False,
        "include_raw_content": False,
    }

    try:
        r = client.post(
            TAVILY_SEARCH_URL,
            json=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            timeout=20.0,
        )
    except httpx.HTTPError as e:
        _last_diag = "bağlantı hatası"
        log.warning("Tavily API bağlantı hatası: %s", e)
        return []

    if r.status_code in (401, 403):
        _last_diag = f"yetki hatası ({r.status_code})"
        _cooldown_until = now + 21600
        if now - _last_issue_notified_at >= 43200:
            _last_issue_notified_at = now
            on_issue("⚠️ Tavily API anahtarı geçersiz veya yetkisiz (401/403). Render ortam değişkenlerindeki TAVILY_API_KEY değerini kontrol et.")
        return []

    if r.status_code in (429, 432, 433):
        _last_diag = f"kota sınırı ({r.status_code})"
        _cooldown_until = now + 21600
        log.warning("Tavily API hız/kota sınırı (%d); 6 saat dinlenmeye alındı.", r.status_code)
        if now - _last_issue_notified_at >= 43200:
            _last_issue_notified_at = now
            on_issue("⚠️ Tavily API aylık/dakikalık kota sınırına ulaştı; 6 saat sonra tekrar denenecek.")
        return []

    if r.status_code >= 400:
        _last_diag = f"HTTP {r.status_code}"
        log.warning("Tavily API beklenmeyen yanıt (%d): %s", r.status_code, r.text[:200])
        return []

    _last_run_at = now
    _daily_used += 1

    try:
        data = r.json()
    except ValueError:
        _last_diag = "geçersiz JSON"
        return []

    raw_results = data.get("results") or []
    jobs: dict[str, Job] = {}
    non_job = 0
    too_old = 0
    for item in raw_results:
        url = urllib.parse.unquote(str(item.get("url") or "").strip())
        if not (LINKEDIN_JOB_RE.search(url) or KARIYER_JOB_RE.search(url)):
            non_job += 1
            continue
        job = _parse_result(item, max_days=days)
        if not job:
            too_old += 1
            continue
        if job.id not in jobs:
            jobs[job.id] = job

    _last_diag = f"200 ({len(jobs)} ilan / {len(raw_results)} sonuç; diger:{non_job}, eski:{too_old})"
    log.info(
        "Tavily API ('%s', bugün %d/%d): %d sonuçtan %d taze ilan ayrıştırıldı (diğer=%d, eski=%d)",
        query,
        _daily_used,
        daily_limit,
        len(raw_results),
        len(jobs),
        non_job,
        too_old,
    )
    return list(jobs.values())

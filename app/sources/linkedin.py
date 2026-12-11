"""LinkedIn çok kanallı (429 hız sınırı korumalı, round-robin + devre kesicili, son 3 gün odaklı) arama modülü.

Kullanılan kanallar:
1. Ana SSR Web Arama (`https://www.linkedin.com/jobs/search`) ve TR SSR (`https://tr.linkedin.com/jobs/search`)
2. Yedek Guest API (`https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search`)
3. Çok Motorlu Arama Köprüsü (`ddgs`: auto / duckduckgo / yahoo / bing)

Her turda tüm sorguları birden atmak yerine döngüsel (round-robin) sorgu çalıştırır ve 429/authwall alan kanalları
dinlenmeye (cooldown) alarak paylaşımlı bulut IP'sinin engellenmesini önler.
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from datetime import date, datetime

import httpx
from bs4 import BeautifulSoup

from app.models import Job, polite_sleep, random_headers
from app.progress import ProgressFn, noop

log = logging.getLogger(__name__)

SSR_SEARCH_URL = "https://www.linkedin.com/jobs/search"
TR_SSR_SEARCH_URL = "https://tr.linkedin.com/jobs/search"
API_SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
WEB_DETAIL_URL = "https://tr.linkedin.com/jobs/view/{id}"
API_DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
SEO_URLS = [
    "https://www.linkedin.com/jobs/finance-intern-jobs-istanbul",
    "https://tr.linkedin.com/jobs/data-analyst-intern-jobs-istanbul",
    "https://www.linkedin.com/jobs/investment-intern-jobs-istanbul",
    "https://tr.linkedin.com/jobs/finans-stajyeri-jobs-istanbul",
]

OLD_SNIPPET_RE = re.compile(
    r"\b(\d+\s+(?:week|weeks|month|months|year|years|hafta|ay|yıl)\s+ago|[4-9]\s+days?\s+ago|[123]\d\s+days?\s+ago)\b",
    re.I,
)

_query_cursor = 0
_seo_cursor = 0
_channel_cooldown: dict[str, float] = {}
_last_issue_notified_at = 0.0
_last_direct_success_at = 0.0
_last_diag = "henüz taranmadı"
_MIN_DIRECT_INTERVAL_SEC = 2400.0  # 45 dk'lık turlara uyması için min. 40 dk koruma aralığı


def last_status_summary() -> str:
    return _last_diag


def _text(el) -> str:
    return el.get_text(" ", strip=True) if el else ""


def _browser_headers() -> dict[str, str]:
    h = random_headers()
    h.update(
        {
            "Referer": "https://www.google.com.tr/",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "cross-site",
            "Upgrade-Insecure-Requests": "1",
        }
    )
    return h


def _is_cooling(channel: str) -> bool:
    return time.time() < _channel_cooldown.get(channel, 0.0)


def _set_cooldown(channel: str, resp: httpx.Response | None = None, default_sec: float = 1800.0) -> None:
    wait_s = default_sec
    if resp is not None:
        ra = (resp.headers.get("Retry-After") or "").strip()
        if ra.isdigit():
            wait_s = min(max(float(ra), 900.0), 3600.0)
    _channel_cooldown[channel] = time.time() + wait_s
    log.info("LinkedIn %s kanalı %.0f dk dinlenmeye alındı.", channel, wait_s / 60)


def is_detail_cooling() -> bool:
    return _is_cooling("DetailAPI") and _is_cooling("DetailWeb")


def _is_blocked_response(resp: httpx.Response) -> bool:
    if resp.status_code in (429, 999, 403):
        return True
    if "authwall" in str(resp.url).lower():
        return True
    if "base-card" not in resp.text and "authwall" in resp.text[:5000].lower():
        return True
    return False


def _check_linkedin_date(dt_iso: str, human_text: str, max_days: int) -> tuple[bool, str]:
    """İlanın son `max_days` (3 gün) içinde yayınlanıp yayınlanmadığını doğrular ve okunaklı tarih döner."""
    today = date.today()
    if dt_iso:
        try:
            posted_date = datetime.strptime(dt_iso[:10], "%Y-%m-%d").date()
            diff = (today - posted_date).days
            if diff > max_days:
                return False, ""
            if diff <= 0:
                label = f"Bugün ({dt_iso[:10]})"
            elif diff == 1:
                label = f"Dün ({dt_iso[:10]})"
            else:
                label = f"{diff} gün önce ({dt_iso[:10]})"
            return True, label
        except ValueError:
            pass

    low = (human_text or "").lower()
    if any(w in low for w in ("week", "hafta", "month", "ay", "year", "yıl")):
        return False, ""
    m = re.search(r"(\d+)\s*(?:day|gün)", low)
    if m and int(m.group(1)) > max_days:
        return False, ""
    return True, human_text or "Son 3 gün içinde"


def _parse_cards(html_text: str, jobs: dict[str, Job], max_days: int) -> int:
    soup = BeautifulSoup(html_text, "html.parser")
    added = 0
    for card in soup.select("div.base-card"):
        m = re.search(r"jobPosting:(\d+)", card.get("data-entity-urn", ""))
        if not m:
            continue
        jid = m.group(1)
        link = card.select_one("a.base-card__full-link")
        time_el = card.select_one("time")
        dt_iso = time_el.get("datetime", "").strip() if time_el else ""
        human_time = _text(time_el)
        is_fresh, label = _check_linkedin_date(dt_iso, human_time, max_days)
        if not is_fresh:
            continue

        jobs[jid] = Job(
            source="LinkedIn",
            native_id=jid,
            title=_text(card.select_one(".base-search-card__title")),
            company=_text(card.select_one(".base-search-card__subtitle")),
            location=_text(card.select_one(".job-search-card__location")),
            url=(link["href"].split("?")[0] if link else f"https://www.linkedin.com/jobs/view/{jid}"),
            posted=label,
            extra={"Yayınlanma": label},
        )
        added += 1
    return added


def _search_via_ddg(jobs: dict[str, Job], max_days: int) -> int:
    """Doğrudan kanallar dinlenmedeyken çok motorlu arama köprüsünden son günlerin LinkedIn staj ilanlarını bulur."""
    from ddgs import DDGS

    queries = [
        "site:linkedin.com/jobs/view Finans Stajyer Istanbul",
        "site:linkedin.com/jobs/view Finance Intern Istanbul",
        "site:linkedin.com/jobs/view Data Analyst Intern Istanbul",
        "site:linkedin.com/jobs/view Investment Treasury Intern Istanbul",
    ]
    backends = ("yahoo", "duckduckgo", "auto", "startpage")
    added = 0
    for q in queries:
        results = []
        for backend in backends:
            for tl in ("w", None):
                try:
                    kwargs = {"region": "tr-tr", "max_results": 10, "backend": backend}
                    if tl:
                        kwargs["timelimit"] = tl
                    results = DDGS().text(q, **kwargs) or []
                    if results:
                        break
                except Exception as e:  # noqa: BLE001
                    log.debug("Arama köprüsü (%s / tl=%s / %s) hatası: %s", backend, tl, q, e)
                    continue
            if results:
                break

        for res in results:
            href = urllib.parse.unquote(res.get("href", ""))
            m = re.search(r"linkedin\.com/jobs/view/[^\"<>?\s]*?(\d{8,12})", href)
            if not m:
                continue
            jid = m.group(1)
            if jid in jobs:
                continue
            raw_title = res.get("title", "")
            snippet = res.get("body", "")
            if OLD_SNIPPET_RE.search(snippet) or OLD_SNIPPET_RE.search(raw_title):
                continue
            title, company = raw_title, "LinkedIn İlanı"
            hm = re.match(r"^(.+?)\s+hiring\s+(.+?)(?:\s+in\s+|\s*\|\s*LinkedIn|$)", raw_title, re.I)
            if hm:
                company, title = hm.group(1).strip(), hm.group(2).strip()
            else:
                title = re.sub(r"\s*[-|]\s*LinkedIn.*$", "", raw_title, flags=re.I).strip()
            jobs[jid] = Job(
                source="LinkedIn",
                native_id=jid,
                title=title,
                company=company,
                location="Istanbul, Turkey",
                url=f"https://www.linkedin.com/jobs/view/{jid}",
                description=snippet,
                posted=f"Son {max_days} gün içinde",
                extra={"Yayınlanma": f"Son {max_days} gün içinde"},
            )
            added += 1
        polite_sleep(1.0, 2.0)
    return added


def _next_seo_url() -> str:
    global _seo_cursor
    u = SEO_URLS[_seo_cursor % len(SEO_URLS)]
    _seo_cursor = (_seo_cursor + 1) % len(SEO_URLS)
    return u


def _next_query_slice(keywords: list[str], queries_per_run: int) -> list[str]:
    global _query_cursor
    if not keywords:
        return []
    count = min(max(int(queries_per_run), 1), len(keywords))
    selected = [keywords[(_query_cursor + i) % len(keywords)] for i in range(count)]
    _query_cursor = (_query_cursor + count) % len(keywords)
    return selected


def search(
    client: httpx.Client,
    keywords: list[str],
    location: str,
    days: int,
    on_issue: ProgressFn = noop,
    queries_per_run: int = 1,
    use_ddg_bridge: bool = True,
    suppress_issue_alert: bool = False,
) -> list[Job]:
    global _last_issue_notified_at, _last_direct_success_at, _last_diag
    now = time.time()
    # LinkedIn'e en fazla ~40 dk'da bir doğrudan istek at (429 önleyici)
    if _last_direct_success_at and (now - _last_direct_success_at) < _MIN_DIRECT_INTERVAL_SEC:
        log.info("LinkedIn bekleme aralığı içinde (son başarılı tarama %.0f dk önce); doğrudan tarama atlanıyor.", (now - _last_direct_success_at) / 60)
        return []

    jobs: dict[str, Job] = {}
    any_direct_ok = False
    diag_parts: list[str] = []
    selected_kws = _next_query_slice(keywords, queries_per_run)

    for kw in selected_kws:
        params = {
            "keywords": kw,
            "location": location,
            "f_E": "1",                       # Deneyim seviyesi: Staj
            "f_TPR": f"r{days * 86400}",      # Son N gün (3 gün = r259200)
            "sortBy": "DD",                   # En yeni yayınlanan ilanlar en üstte
            "position": "1",
            "pageNum": "0",
        }
        seo_url = _next_seo_url()
        # Tek turda en fazla 2 temiz kanal dene (GuestAPI konut IP'sinde bile 429 verdiği için çıkarıldı)
        primary_ssr = ("TR_SSR", TR_SSR_SEARCH_URL, params) if _is_cooling("SSR") else ("SSR", SSR_SEARCH_URL, params)
        channels = [primary_ssr, ("SEO", seo_url, None)]

        fetched = False
        attempted = 0
        for endpoint_name, url, req_params in channels:
            if _is_cooling(endpoint_name):
                diag_parts.append(f"{endpoint_name}:cooling")
                continue
            if attempted > 0:
                polite_sleep(4.0, 7.0)
            attempted += 1
            try:
                if hasattr(client, "cookies"):
                    client.cookies.clear()
                r = client.get(url, params=req_params, headers=random_headers(), timeout=15.0)
                if _is_blocked_response(r):
                    diag_parts.append(f"{endpoint_name}:{r.status_code}")
                    _set_cooldown(endpoint_name, r, default_sec=1800.0)
                    continue
                r.raise_for_status()
                added = _parse_cards(r.text, jobs, max_days=days)
                diag_parts.append(f"{endpoint_name}:{r.status_code}({added})")
                fetched = True
                any_direct_ok = True
                _last_direct_success_at = time.time()
                break
            except httpx.HTTPError as e:
                resp = getattr(e, "response", None)
                code = getattr(resp, "status_code", "err") if resp is not None else "err"
                diag_parts.append(f"{endpoint_name}:{code}")
                if resp is not None and code in (429, 999, 403):
                    _set_cooldown(endpoint_name, resp, default_sec=1800.0)
                log.debug("LinkedIn %s hatası (%s): %s", endpoint_name, kw, e)
                continue

        if not fetched:
            log.info("LinkedIn doğrudan kanallar '%s' için yanıt vermedi.", kw)
        if len(selected_kws) > 1:
            polite_sleep(4.0, 7.0)

    # Doğrudan kanallar dinlenmedeyse / engellendiyse arama motoru köprüsünü çalıştır
    if not any_direct_ok:
        if use_ddg_bridge:
            ddg_added = _search_via_ddg(jobs, max_days=days)
            diag_parts.append(f"Bridge:{ddg_added}")
            if ddg_added:
                log.info("Arama motoru köprüsünden %d yeni LinkedIn ilanı bulundu", ddg_added)
        else:
            diag_parts.append("Bridge:Tavily")

    _last_diag = ", ".join(diag_parts) or "idle"

    if not jobs and not any_direct_ok and not suppress_issue_alert:
        now = time.time()
        if now - _last_issue_notified_at >= 21600:
            _last_issue_notified_at = now
            on_issue(
                f"⚠️ LinkedIn bulut IP'sine geçici hız sınırı koydu ({_last_diag}); "
                "soğuma sonrası tekrar denenecek (Youthall ve Kariyer.net taraması kesintisiz devam ediyor)."
            )

    log.info("LinkedIn (son %d gün, %d sorgu, %s): toplam %d taze ilan bulundu", days, len(selected_kws), _last_diag, len(jobs))
    return list(jobs.values())


def fetch_detail(client: httpx.Client, job: Job) -> Job:
    """Önce Guest Detail API'sini, 429/soğumada doğrudan web sayfasını dener.
    429/999/403 alan kanalı dinlenmeye alır; ikisi de kapalıysa kart bilgisiyle devam eder."""
    for ch_name, url_tpl in (("DetailAPI", API_DETAIL_URL), ("DetailWeb", WEB_DETAIL_URL)):
        if _is_cooling(ch_name):
            continue
        try:
            if hasattr(client, "cookies"):
                client.cookies.clear()
            r = client.get(url_tpl.format(id=job.native_id), headers=random_headers(), timeout=10.0)
            if r.status_code in (429, 999, 403) or "authwall" in str(r.url).lower():
                _set_cooldown(ch_name, r, default_sec=1800.0)
                continue
            r.raise_for_status()
            soup = BeautifulSoup(r.text, "html.parser")
            desc = _text(soup.select_one(".show-more-less-html__markup, .description__text"))
            if desc:
                job.description = desc
                for item in soup.select(".description__job-criteria-item"):
                    key = _text(item.select_one(".description__job-criteria-subheader"))
                    val = _text(item.select_one(".description__job-criteria-text"))
                    if key:
                        job.extra[key] = val
                if not job.title or job.company == "LinkedIn İlanı":
                    t = _text(soup.select_one(".top-card-layout__title, h1, h2"))
                    c = _text(soup.select_one(".topcard__org-name-link, .top-card-layout__second-subline a"))
                    if t:
                        job.title = t
                    if c:
                        job.company = c
                if not job.location:
                    job.location = _text(soup.select_one(".topcard__flavor--bullet"))
                return job
        except httpx.HTTPError as e:
            resp = getattr(e, "response", None)
            if resp is not None and getattr(resp, "status_code", 0) in (429, 999, 403):
                _set_cooldown(ch_name, resp, default_sec=3600.0)
            log.debug("LinkedIn detay alternatif kanal hatası (%s / %s): %s", ch_name, job.native_id, e)
            continue

    job.extra["_detail_fallback"] = "1"
    if not job.description and job.title:
        job.description = f"{job.title} — {job.company} ({job.location})"
    return job

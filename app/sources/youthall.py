"""Youthall.com staj & genç yetenek ilanları (bulut IP dostu, Schema.org JobPosting JSON-LD destekli)."""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime

import httpx
from bs4 import BeautifulSoup

from app.models import Job, polite_sleep, random_headers
from app.progress import ProgressFn, noop

log = logging.getLogger(__name__)

JOB_URL_RE = re.compile(r"https://www\.youthall\.com/(?:tr|en)/([A-Za-z0-9._-]+)/([a-z0-9-]+_(\d+))/")


def _slug_to_title(slug: str) -> str:
    base = re.sub(r"_\d+$", "", slug)
    return base.replace("-", " ").strip().title()


def _format_date_label(dt_iso: str, max_days: int) -> tuple[bool, str]:
    if not dt_iso:
        return True, "Yeni"
    try:
        posted_date = datetime.strptime(dt_iso[:10], "%Y-%m-%d").date()
        diff = (date.today() - posted_date).days
        if diff > max_days:
            return False, ""
        if diff <= 0:
            return True, f"Bugün ({dt_iso[:10]})"
        if diff == 1:
            return True, f"Dün ({dt_iso[:10]})"
        return True, f"{diff} gün önce ({dt_iso[:10]})"
    except ValueError:
        return True, dt_iso[:10]


def search(
    client: httpx.Client,
    urls: list[str],
    on_issue: ProgressFn = noop,
) -> list[Job]:
    jobs: dict[str, Job] = {}
    for url in urls:
        try:
            r = client.get(url, headers=random_headers(), timeout=15.0)
            r.raise_for_status()
        except httpx.HTTPError as e:
            log.info("Youthall listeleme hatası (%s): %s", url, e)
            continue

        for m in JOB_URL_RE.finditer(r.text):
            full_url, org_slug, job_slug, num_id = m.group(0), m.group(1), m.group(2), m.group(3)
            nid = f"{org_slug.lower()}_{num_id}"
            if nid in jobs:
                continue
            jobs[nid] = Job(
                source="Youthall",
                native_id=nid,
                title=_slug_to_title(job_slug),
                company=org_slug,
                location="İstanbul",
                url=full_url,
                extra={"Pozisyon": "Stajyer / Genç Yetenek"},
            )
        polite_sleep(1.0, 2.0)

    log.info("Youthall: %d benzersiz ilan bulundu", len(jobs))
    return list(jobs.values())


def _extract_job_posting_ld(html_text: str) -> dict | None:
    for m in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", html_text, re.S | re.I):
        raw = m.group(1).strip()
        if "JobPosting" not in raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        items = parsed if isinstance(parsed, list) else [parsed]
        for obj in items:
            if isinstance(obj, dict) and obj.get("@type") == "JobPosting":
                return obj
    return None


def fetch_detail(client: httpx.Client, job: Job, max_days: int = 14) -> Job:
    try:
        r = client.get(job.url, headers=random_headers(), timeout=12.0)
        r.raise_for_status()
    except httpx.HTTPError as e:
        log.debug("Youthall detay hatası (%s): %s", job.native_id, e)
        return job

    data = _extract_job_posting_ld(r.text)
    if data:
        is_fresh, label = _format_date_label(str(data.get("datePosted", "")), max_days=max_days)
        if not is_fresh:
            job.description = ""
            job.extra["_too_old"] = "1"
            return job

        if data.get("title"):
            job.title = str(data["title"]).strip()
        org = data.get("hiringOrganization")
        if isinstance(org, dict) and org.get("name"):
            job.company = str(org["name"]).strip()

        loc = data.get("jobLocation")
        if isinstance(loc, list) and loc:
            loc = loc[0]
        if isinstance(loc, dict):
            addr = loc.get("address") or {}
            if isinstance(addr, dict):
                city = addr.get("addressLocality") or addr.get("addressRegion") or ""
                if city:
                    job.location = str(city).strip()

        raw_desc = str(data.get("description") or "")
        if raw_desc:
            job.description = BeautifulSoup(raw_desc, "html.parser").get_text(" ", strip=True)
        job.posted = label
        job.extra["Yayınlanma"] = label
        return job

    soup = BeautifulSoup(r.text, "html.parser")
    h1 = soup.select_one("h1")
    if h1:
        job.title = h1.get_text(" ", strip=True)
    meta_desc = soup.select_one('meta[name="description"]')
    if meta_desc and meta_desc.get("content"):
        job.description = meta_desc["content"].strip()
    return job

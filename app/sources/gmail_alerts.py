"""Gmail'e gelen LinkedIn / Kariyer.net ilan alarmı e-postalarını IMAP ile okur."""
from __future__ import annotations

import email
import imaplib
import logging
import re
import ssl
from datetime import datetime, timedelta
from email.header import decode_header, make_header

import certifi
import httpx
from bs4 import BeautifulSoup

from app.config import env
from app.models import Job
from app.sources import kariyernet

log = logging.getLogger(__name__)

SENDERS = ["linkedin.com", "kariyer.net"]
LINK_RE = re.compile(r"https?://[^\s\"'<>]+")
_GENERIC_ANCHOR_TEXTS = {"view job", "apply", "apply now", "ilana git", "başvur", "incele", "see more", "see job"}


def _body(msg: email.message.Message) -> str:
    parts = msg.walk() if msg.is_multipart() else [msg]
    out = []
    for p in parts:
        if p.get_content_type() in ("text/html", "text/plain"):
            payload = p.get_payload(decode=True)
            if payload:
                out.append(payload.decode(p.get_content_charset() or "utf-8", errors="ignore"))
    return "\n".join(out)


def _extract_linkedin_jobs_from_html(body: str) -> dict[str, Job]:
    """LinkedIn iş alarmı e-postasından ilan ID'siyle birlikte başlık, şirket ve konum bilgisini de çıkarır."""
    jobs: dict[str, Job] = {}
    soup = BeautifulSoup(body, "html.parser")
    for a in soup.find_all("a", href=True):
        m = re.search(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", a["href"])
        if not m:
            continue
        jid = m.group(1)
        cand_title = a.get_text(" ", strip=True)
        if cand_title.lower() in _GENERIC_ANCHOR_TEXTS or len(cand_title) < 3:
            cand_title = ""

        company, location = "LinkedIn Alarmı", "Istanbul, Turkey"
        container = a.find_parent(["td", "div", "li", "tr"])
        if container:
            lines = [ln.strip() for ln in container.get_text("\n", strip=True).splitlines() if ln.strip()]
            # Başlıktan sonraki satırlarda şirket ve konum bilgisini yakala
            after = lines
            if cand_title:
                for idx, ln in enumerate(lines):
                    if cand_title in ln:
                        after = lines[idx + 1 :]
                        break
            filtered = [ln for ln in after if ln.lower() not in _GENERIC_ANCHOR_TEXTS and "http" not in ln.lower()]
            if filtered:
                company = filtered[0][:120]
            if len(filtered) >= 2:
                location = filtered[1][:120]

        existing = jobs.get(f"li{jid}")
        if existing and existing.title and not cand_title:
            continue

        jobs[f"li{jid}"] = Job(
            source="LinkedIn",
            native_id=jid,
            title=cand_title,
            company=company,
            location=location,
            url=f"https://www.linkedin.com/jobs/view/{jid}",
            description=f"{cand_title} — {company} ({location})" if cand_title else "",
            posted="E-posta alarmı",
            extra={"Yayınlanma": "E-posta alarmı"},
        )

    for jid in set(re.findall(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", body)):
        key = f"li{jid}"
        if key not in jobs:
            jobs[key] = Job(
                source="LinkedIn",
                native_id=jid,
                title="",
                company="",
                location="",
                url=f"https://www.linkedin.com/jobs/view/{jid}",
                posted="E-posta alarmı",
                extra={"Yayınlanma": "E-posta alarmı"},
            )
    return jobs


def fetch(client: httpx.Client, lookback_days: int) -> list[Job]:
    address = env("GMAIL_ADDRESS", required=False)
    password = env("GMAIL_APP_PASSWORD", required=False)
    if not address or not password:
        log.info("Gmail bilgileri yok; e-posta alarmları atlanıyor.")
        return []

    ctx = ssl.create_default_context(cafile=certifi.where())
    since = (datetime.now() - timedelta(days=lookback_days)).strftime("%d-%b-%Y")
    jobs: dict[str, Job] = {}

    try:
        imap = imaplib.IMAP4_SSL("imap.gmail.com", ssl_context=ctx)
        imap.login(address, password.replace(" ", ""))
        imap.select("INBOX", readonly=True)
    except Exception as e:  # noqa: BLE001
        log.warning("Gmail'e bağlanılamadı: %s", e)
        return []

    try:
        for sender in SENDERS:
            _, data = imap.search(None, f'(FROM "{sender}" SINCE {since})')
            for num in data[0].split():
                _, msg_data = imap.fetch(num, "(RFC822)")
                msg = email.message_from_bytes(msg_data[0][1])
                subject = str(make_header(decode_header(msg.get("Subject", ""))))
                body = _body(msg)
                links = set(LINK_RE.findall(body))

                if "linkedin" in sender:
                    jobs.update(_extract_linkedin_jobs_from_html(body))
                else:
                    resolved = 0
                    for link in links:
                        job = kariyernet.job_from_url(link)
                        # Takip (yönlendirme) linklerini çözmeyi dene
                        if job is None and "kariyer" in link and resolved < 20:
                            try:
                                resolved += 1
                                job = kariyernet.job_from_url(str(client.head(link).url))
                            except httpx.HTTPError:
                                pass
                        if job:
                            jobs[f"kn{job.native_id}"] = job
                log.debug("E-posta işlendi: %s", subject)
    finally:
        imap.logout()

    log.info("Gmail alarmları: %d ilan bulundu", len(jobs))
    return list(jobs.values())

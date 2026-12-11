"""Tüm kaynaklardan ilanları toplar, ön filtreler, tekilleştirir ve veritabanına kaydeder.

Kullanım (test):
    python -m app.collector
"""
from __future__ import annotations

import json
import logging
import re
from itertools import zip_longest

from app import storage
from app.config import path, settings
from app.models import Job, http_client, polite_sleep
from app.progress import ProgressFn, noop
from app.sources import gmail_alerts, google_jobs, kariyernet, linkedin, tavily_search, youthall

log = logging.getLogger(__name__)

INTERN_RE = re.compile(r"staj|intern|trainee|we plus|genç yetenek|young talent|öğrenci|student", re.I)
LOCATION_OK = ("istanbul", "turkiye", "turkey", "remote", "uzaktan")
_GENERIC_ROLE_WORDS = {
    "stajyer", "stajyeri", "stajyerlik", "staj", "intern", "internship", "interns",
    "uzun", "donem", "long", "term", "proje", "bazli", "project", "based",
    "ogrenci", "student", "yonetim", "yonetimi", "management",
}
_TR_FOLD = str.maketrans({"İ": "i", "I": "i", "ı": "i", "Ü": "u", "ü": "u", "Ö": "o", "ö": "o", "Ş": "s", "ş": "s", "Ğ": "g", "ğ": "g", "Ç": "c", "ç": "c"})


def _norm(s: str) -> str:
    """Türkçe karakterleri sadeleştirip küçük harfe çevirir."""
    return (s or "").translate(_TR_FOLD).lower()


def _build_relevance_terms(cfg: dict) -> list[str]:
    """config.yaml include_keywords ve data/profile.json CV becerilerinden yerel eşleşme listesi üretir."""
    raw_terms: list[str] = list(cfg["search"].get("include_keywords", []))
    prof_path = path("profile_json")
    if prof_path.exists():
        try:
            prof = json.loads(prof_path.read_text(encoding="utf-8"))
            raw_terms.extend(prof.get("technical_skills", []))
            raw_terms.extend(prof.get("finance_skills", []))
            for role in prof.get("target_roles", []):
                role_tokens = [tok for tok in re.split(r"[^a-z0-9]+", _norm(role)) if len(tok) >= 2 and tok not in _GENERIC_ROLE_WORDS]
                raw_terms.extend(role_tokens)
                if role_tokens:
                    raw_terms.append(" ".join(role_tokens))
        except Exception as e:  # noqa: BLE001
            log.debug("Profil ön filtre terimleri okunamadı: %s", e)

    seen: set[str] = set()
    terms: list[str] = []
    for item in raw_terms:
        t = _norm(str(item)).strip()
        if len(t) >= 2 and t not in _GENERIC_ROLE_WORDS and t not in seen:
            seen.add(t)
            terms.append(t)
    return terms


def _matches_cv_domain(job: Job, terms: list[str]) -> bool:
    """Başlık, açıklama veya ek bilgilerde CV/alan terimlerinden en az birinin geçip geçmediğini kontrol eder."""
    if not terms:
        return True
    extra_txt = " ".join(str(v) for v in (job.extra or {}).values())
    haystack = _norm(f"{job.title} {job.description} {extra_txt}")
    for t in terms:
        if len(t) <= 4:
            if re.search(rf"(?<!\w){re.escape(t)}(?!\w)", haystack):
                return True
        elif t in haystack:
            return True
    return False


def _prefilter(job: Job, excludes: list[str]) -> bool:
    """LLM'e gitmeden önce bariz uyumsuz ilanları eler (maliyet ve hız için)."""
    title = _norm(job.title or "")
    if any(_norm(x) in title for x in excludes):
        return False
    require_intern = job.source in ("Kariyer.net", "Google Jobs") or bool(job.extra.get("_require_intern"))
    if require_intern and title:
        pos_meta = _norm(f"{job.extra.get('Pozisyon', '')} {job.extra.get('Çalışma Tipi', '')}")
        if not (INTERN_RE.search(title) or "staj" in pos_meta or "intern" in pos_meta):
            return False
    loc = _norm(job.location or "")
    if loc and not any(x in loc for x in LOCATION_OK):
        return False
    return True


def collect(on_issue: ProgressFn = noop) -> list[Job]:
    cfg = settings()
    s, src = cfg["search"], cfg["sources"]
    found: list[Job] = []

    tavily_cfg = src.get("tavily", {})
    gjobs_cfg = src.get("google_jobs", {})
    tavily_active = bool(tavily_cfg.get("enabled", True)) and tavily_search.is_configured()
    gjobs_active = bool(gjobs_cfg.get("enabled", True)) and google_jobs.is_configured()
    cloud_api_active = tavily_active or gjobs_active

    with http_client() as client:
        if src["linkedin"]["enabled"]:
            found += linkedin.search(
                client,
                s["keywords"],
                src["linkedin"]["location"],
                src["linkedin"]["posted_within_days"],
                on_issue=on_issue,
                queries_per_run=src["linkedin"].get("queries_per_run", 1),
                use_ddg_bridge=not tavily_active,
                suppress_issue_alert=cloud_api_active,
            )
        if tavily_active:
            found += tavily_search.search(
                client,
                queries=tavily_cfg.get("queries"),
                domains=tavily_cfg.get("domains"),
                days=tavily_cfg.get("days", src["linkedin"]["posted_within_days"]),
                max_results=tavily_cfg.get("max_results", 15),
                daily_limit=tavily_cfg.get("daily_limit", 30),
                min_interval_minutes=tavily_cfg.get("min_interval_minutes", 35),
                on_issue=on_issue,
            )
        if gjobs_active:
            found += google_jobs.search(
                client,
                queries=gjobs_cfg.get("queries"),
                location=gjobs_cfg.get("location", src["linkedin"]["location"]),
                days=gjobs_cfg.get("days", src["linkedin"]["posted_within_days"]),
                daily_limit=gjobs_cfg.get("daily_limit", 7),
                min_interval_minutes=gjobs_cfg.get("min_interval_minutes", 180),
                on_issue=on_issue,
            )
        if src["kariyernet"]["enabled"]:
            found += kariyernet.search(
                client,
                src["kariyernet"]["queries"],
                on_issue=on_issue,
                use_bridge=not tavily_active,
            )
        if src.get("youthall", {}).get("enabled"):
            found += youthall.search(client, src["youthall"]["urls"], on_issue=on_issue)
        if src["gmail"]["enabled"]:
            found += gmail_alerts.fetch(client, src["gmail"]["lookback_days"])

        new_jobs: list[Job] = []
        seen_fp: set[str] = set()
        for job in found:
            if storage.is_seen(job) or job.id in {j.id for j in new_jobs}:
                continue
            if job.title and job.fingerprint in seen_fp:
                continue
            if not _prefilter(job, s["exclude_keywords"]):
                continue
            new_jobs.append(job)
            if job.title:
                seen_fp.add(job.fingerprint)

        # Kaynakları sırayla karıştır ki limit bir kaynağı tamamen dışarıda bırakmasın
        by_src: dict[str, list[Job]] = {}
        for j in new_jobs:
            by_src.setdefault(j.source, []).append(j)
        mixed = [j for grp in zip_longest(*by_src.values()) for j in grp if j]

        limit = src["max_new_jobs_per_run"]
        if len(mixed) > limit:
            log.info("%d yeni ilan var, bu turda %d tanesi işlenecek (kalanlar sonraki turda).", len(mixed), limit)
            mixed = mixed[:limit]

        result = []
        failures: dict[str, int] = {}
        skipped_sources: set[str] = set()
        relevance_terms = _build_relevance_terms(cfg)
        for job in mixed:
            was_fallback = False
            api_enriched = bool(job.extra.pop("_api_enriched", None))
            if api_enriched and len(job.description or "") >= 120:
                was_fallback = True  # Tavily / Google Jobs zaten zengin açıklama getirdi; 429/403 riskine girme
            elif job.source == "Google Jobs":
                was_fallback = True
            elif job.source == "LinkedIn" and linkedin.is_detail_cooling():
                was_fallback = True
                if not job.description and job.title:
                    job.description = f"{job.title} — {job.company} ({job.location})"
            else:
                if failures.get(job.source, 0) >= 2:
                    if job.source not in skipped_sources:
                        skipped_sources.add(job.source)
                        on_issue(f"⚠️ {job.source} ilan detaylarında hız sınırı koydu; kalan {job.source} ilanları sonraki tura bırakıldı.")
                    continue
                if job.source == "LinkedIn":
                    job = linkedin.fetch_detail(client, job)
                elif job.source == "Youthall":
                    job = youthall.fetch_detail(client, job, max_days=src.get("youthall", {}).get("max_days", 14))
                else:
                    job = kariyernet.fetch_detail(client, job)
                was_fallback = bool(job.extra.pop("_detail_fallback", None))
                if job.extra.pop("_too_old", None):
                    continue
                if not was_fallback:
                    polite_sleep(3.5, 6.5) if job.source == "LinkedIn" else polite_sleep(2.5, 5.0)
            if not job.description:
                failures[job.source] = failures.get(job.source, 0) + 1
                continue  # Kaydetme; sonraki turda tekrar denenecek
            failures[job.source] = 0
            # E-postadan gelen ilanlar başlık bilgisi şimdi geldiği için tekrar filtrelenir
            if not job.title or not _prefilter(job, s["exclude_keywords"]) or storage.is_seen(job):
                continue
            job.extra.pop("_require_intern", None)
            if not _matches_cv_domain(job, relevance_terms):
                storage.add(job)
                storage.set_match(
                    job.id,
                    0,
                    {"score": 0, "is_internship": False, "reason": "Yerel CV/alan ön filtresinden geçmedi (Gemini kotası harcanmadı)."},
                    "below",
                )
                log.info("Yerel ön filtre elendi (kota harcanmadı): %s — %s", job.title, job.company)
                continue
            storage.add(job)
            result.append(job)

    log.info("Toplam %d yeni ilan kaydedildi.", len(result))
    return result


if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    jobs = collect()
    print(f"\n✅ {len(jobs)} yeni ilan:\n")
    for j in jobs:
        print(f"[{j.source}] {j.title} — {j.company} ({j.location}) | açıklama: {len(j.description)} krk")
        print(f"   {j.url}")

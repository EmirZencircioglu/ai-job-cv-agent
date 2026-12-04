"""Gemini istemcisi için ortak yardımcılar (akıllı bekleme ve sessiz yedek model geçişli)."""
from __future__ import annotations

import logging
import re
import time
from functools import lru_cache
from typing import TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel

from app import usage
from app.config import env, settings
from app.progress import ProgressFn, noop

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

# Model bazlı geçici bekleme süreleri (model_adı -> unix_timestamp)
# 429 (kota) alan model 2 saat, 503 (yoğunluk) alan model 15 dakika, 404 alan model 24 saat dinlendirilir.
_cooldown_until: dict[str, float] = {}


class AllModelsUnavailableError(RuntimeError):
    """Zincirdeki tüm Gemini modelleri kota/yoğunluk/hata nedeniyle geçici olarak kullanılamadığında fırlatılır."""


@lru_cache
def client() -> genai.Client:
    # preview ve -latest modelleri yalnızca v1beta uç noktasında bulunduğu için sürümü açıkça sabitliyoruz
    return genai.Client(
        api_key=env("GEMINI_API_KEY"),
        http_options=types.HttpOptions(api_version="v1beta"),
    )


def _parse_retry_delay_seconds(msg: str) -> float:
    """Google 429 yanıtındaki retryDelay / 'retry in XhYmZs' süresini saniyeye çevirir ([300, 43200] sn)."""
    m_json = re.search(r'retryDelay["\'\s:]+(\d+(?:\.\d+)?)s', msg)
    if m_json:
        return min(max(float(m_json.group(1)), 300.0), 43200.0)
    m_human = re.search(r"retry in\s+(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", msg, re.I)
    if m_human and any(m_human.groups()):
        h = float(m_human.group(1) or 0)
        m = float(m_human.group(2) or 0)
        s = float(m_human.group(3) or 0)
        return min(max(h * 3600 + m * 60 + s, 300.0), 43200.0)
    return 7200.0


def _candidate_models(tier: str = "default") -> list[str]:
    cfg = settings()["gemini"]
    default_chain = [cfg["model"], *cfg.get("fallback_models", [])]
    if tier == "fast":
        raw = cfg.get("scoring_models") or default_chain
    elif tier == "quality":
        raw = cfg.get("tailoring_models") or default_chain
    else:
        raw = default_chain
    all_models = list(dict.fromkeys(raw))
    now = time.time()
    # Önce bekleme süresi (cooldown) olmayan modelleri dene
    active = [m for m in all_models if _cooldown_until.get(m, 0) <= now]
    if not active:
        # Hepsi beklemedeyse en erken açılacak olandan başlayarak sırala
        return sorted(all_models, key=lambda m: _cooldown_until.get(m, 0))
    return active


def generate_structured(
    contents: list,
    schema: type[T],
    system: str | None = None,
    on_issue: ProgressFn = noop,
    tier: str = "default",
) -> T:
    """Gemini/Gemma'dan verilen Pydantic şemasına uygun JSON yanıt alır.
    Görev türüne göre (fast / quality) model havuzu seçer, kota (429) veya yoğunluk (503) durumunda
    sessizce sıradaki modele geçer ve Google'ın retryDelay süresine göre dinlendirir.
    """
    last_err: Exception | None = None
    for model_name in _candidate_models(tier):
        try:
            response = client().models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system,
                    response_mime_type="application/json",
                    response_schema=schema,
                    temperature=0.2,
                ),
            )
            usage.record(model_name, "ok")
            _cooldown_until.pop(model_name, None)
            if response.parsed is not None:
                return response.parsed
            return schema.model_validate_json(response.text)
        except Exception as e:  # noqa: BLE001
            last_err = e
            msg = str(e)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                wait_s = _parse_retry_delay_seconds(msg)
                log.info("Gemini %s kotası doldu (%d dk dinlendiriliyor), yedek modele geçiliyor...", model_name, round(wait_s / 60))
                usage.record(model_name, "quota")
                _cooldown_until[model_name] = time.time() + wait_s
                continue
            if "404" in msg or "NOT_FOUND" in msg:
                log.warning("Gemini %s modeli bulunamadı (404 — 24 saat dinlendiriliyor), yedek modele geçiliyor...", model_name)
                usage.record(model_name, "error")
                _cooldown_until[model_name] = time.time() + 86400
                continue
            if "503" in msg or "UNAVAILABLE" in msg:
                log.info("Gemini %s şu an yoğun (15 dk dinlendiriliyor), yedek modele geçiliyor...", model_name)
                usage.record(model_name, "busy")
                _cooldown_until[model_name] = time.time() + 900
                continue
            if any(k in f"{type(e).__name__} {msg}" for k in ("ReadError", "ConnectError", "Timeout", "ServerError", "500", "502", "504")):
                log.info("Gemini %s anlık ağ/sunucu kesintisi (%s), sıradaki modele geçiliyor...", model_name, type(e).__name__)
                continue
            usage.record(model_name, "error")
            raise
    raise AllModelsUnavailableError(f"Tüm Gemini modelleri geçici olarak kullanılamıyor: {last_err}")

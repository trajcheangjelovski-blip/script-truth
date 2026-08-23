#!/usr/bin/env python3
"""AI + deterministic priority scoring for Auto Retruth.

The model only scores editorial urgency. Queue mutations remain deterministic
Python logic in auto_retruth.py so an AI/API failure cannot delete tasks or
arbitrarily rewrite the schedule.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

BASE_DIR = Path(__file__).resolve().parent
USAGE_FILE = BASE_DIR / "ai_priority_usage.json"
USER_AGENT = "personal-scheduler-ai-priority/1.0"

DEFAULT_MODEL = "gpt-5-nano"
DEFAULT_INSTRUCTIONS = """You are an editorial urgency classifier for a news social-media scheduler.
Score ONE news item from 0 to 100 for how soon it should be surfaced compared with ordinary queued news.
This is ranking/classification only. Do not write political persuasion or social copy.

Scoring guidance:
- 90-100: genuinely breaking/time-sensitive major development that loses substantial value if delayed.
- 75-89: very important/current; should be near the front of the queue.
- 55-74: strong normal news priority.
- 30-54: normal/filler.
- 0-29: low urgency, evergreen, sports/entertainment filler unless itself major breaking news.
- A routine mention of Donald Trump is important but is not automatically "breaking".
- A genuinely breaking Trump/White House/political development should score very high.
- Major US terror attacks, mass-casualty attacks, catastrophic US disasters, and major aviation/infrastructure disasters are top-tier urgent stories.
- Major international terror attacks or globally significant disasters with large casualties/evacuations/widespread impact should also score near the top.
- Distinguish confirmed attacks from suspected/possible terror motives or unverified reports; suspected/unverified claims should not receive automatic emergency-ASAP treatment.
- Sports can score high only for a truly major breaking event.

Return only the requested structured data. Keep reason short and factual."""


def _read_usage() -> dict:
    if USAGE_FILE.exists():
        try:
            data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {
        "total_calls": 0,
        "successful_calls": 0,
        "failed_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "last_call": None,
        "last_error": None,
    }


def _write_usage(data: dict) -> None:
    try:
        USAGE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def record_usage(response_data: dict | None = None, error: str | None = None) -> None:
    data = _read_usage()
    data["total_calls"] = int(data.get("total_calls", 0) or 0) + 1
    data["last_call"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if error:
        data["failed_calls"] = int(data.get("failed_calls", 0) or 0) + 1
        data["last_error"] = str(error)[:500]
    else:
        data["successful_calls"] = int(data.get("successful_calls", 0) or 0) + 1
        data["last_error"] = None
        usage = (response_data or {}).get("usage") or {}
        inp = int(usage.get("input_tokens", 0) or 0)
        out = int(usage.get("output_tokens", 0) or 0)
        total = int(usage.get("total_tokens", inp + out) or (inp + out))
        data["input_tokens"] = int(data.get("input_tokens", 0) or 0) + inp
        data["output_tokens"] = int(data.get("output_tokens", 0) or 0) + out
        data["total_tokens"] = int(data.get("total_tokens", 0) or 0) + total
    _write_usage(data)


def usage_summary() -> dict:
    return _read_usage()


def _extract_response_text(data: dict) -> str:
    direct = data.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for content in item.get("content") or []:
            if isinstance(content, dict) and content.get("type") == "output_text":
                text = content.get("text")
                if isinstance(text, str) and text.strip():
                    return text.strip()
    return ""


def _json_from_text(text: str) -> dict:
    value = str(text or "").strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.I)
        value = re.sub(r"\s*```$", "", value)
    try:
        data = json.loads(value)
        return data if isinstance(data, dict) else {}
    except Exception:
        match = re.search(r"\{.*\}", value, flags=re.S)
        if match:
            try:
                data = json.loads(match.group(0))
                return data if isinstance(data, dict) else {}
            except Exception:
                pass
    return {}


def _contains_any(text: str, values: tuple[str, ...]) -> bool:
    return any(v in text for v in values)


_US_PLACES = (
    "united states", "u.s.", "u.s ", " usa ", "america", "american",
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
    "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming", "washington dc", "washington, d.c.", "d.c.",
    "los angeles", "chicago", "houston", "phoenix", "philadelphia", "san antonio", "san diego",
    "dallas", "austin", "jacksonville", "san francisco", "seattle", "denver", "boston", "miami",
)

_TERROR_TERMS = (
    "terror attack", "terrorist attack", "terrorism", "terrorist", "terror cell", "terror motive", "terror-related", "isis", "islamic state",
    "al-qaeda", "al qaeda",
)
_ATTACK_TERMS = (
    " attack", "attacks", "attacked", "bombing", "bomb blast", "explosion", "shooting", "gunfire",
    "hostage", "ramming", "stabbing", "suicide bomber", "suicide bombing",
)
_SUSPECTED_TERMS = (
    "suspected", "possible terror", "possible terrorism", "potential terror", "investigating terror",
    "terror motive", "may be terrorism", "could be terrorism", "unconfirmed", "reports of", "reportedly",
)
_DISASTER_TERMS = (
    "earthquake", "tsunami", "hurricane", "tornado", "wildfire", "forest fire", "flood", "flooding",
    "landslide", "mudslide", "volcanic eruption", "volcano erupts", "cyclone", "typhoon", "dam collapse",
    "dam failure", "bridge collapse", "building collapse", "infrastructure collapse", "train derailment",
)
_AVIATION_TERMS = (
    "plane crash", "aircraft crash", "airliner crash", "passenger jet crash", "jet crash", "helicopter crash",
    "aircraft down", "plane goes down", "aviation disaster",
)
_SCALE_TERMS = (
    "catastrophic", "catastrophe", "massive", "major", "devastating", "deadly", "fatalities", "killed",
    " dead", "deaths", "casualties", "missing", "evacuation", "evacuated", "state of emergency", "widespread",
    "hundreds", "thousands", "dozens", "destroyed", "destruction", "collapsed", "mass casualty",
)
_MASS_ATTACK_TERMS = ("mass shooting", "mass casualty attack", "multiple people killed", "multiple fatalities")


def _looks_us(text: str, categories: list[str]) -> bool:
    if any(c.casefold() in {"us", "u.s.", "us news", "u.s. news", "united states", "america", "national"} for c in categories):
        return True
    padded = f" {text.lower()} "
    return _contains_any(padded, _US_PLACES)


def _severe_natural_signal(text: str) -> bool:
    low = text.lower()
    if "earthquake" in low:
        patterns = (
            r"\bmagnitude\s+([6-9](?:\.\d+)?)\b",
            r"\b([6-9](?:\.\d+)?)\s*-?magnitude\s+earthquake\b",
            r"\bearthquake\b.{0,35}\b([6-9](?:\.\d+)?)\b",
        )
        for pat in patterns:
            m = re.search(pat, low)
            if m:
                try:
                    if float(m.group(1)) >= 6.5:
                        return True
                except Exception:
                    pass
    if re.search(r"\bcategory\s*[45]\b", low) and _contains_any(low, ("hurricane", "cyclone", "typhoon")):
        return True
    if re.search(r"\bef[- ]?[45]\b", low) and "tornado" in low:
        return True
    if re.search(r"\b(?:[1-9]\d{3,}|thousands of)\s+acres\b", low) and _contains_any(low, ("wildfire", "forest fire")):
        return True
    return False


def _large_casualty_signal(text: str) -> bool:
    low = text.lower()
    if _contains_any(low, ("dozens", "hundreds", "thousands", "mass casualty")):
        return True
    for m in re.finditer(r"\b(\d{1,5})\s+(?:people\s+)?(?:killed|dead|deaths|fatalities|casualties|injured|missing)\b", low):
        try:
            if int(m.group(1)) >= 10:
                return True
        except Exception:
            pass
    return False


def detect_critical_event(title: str, preview: str, categories: list[str] | tuple[str, ...]) -> dict:
    """Deterministic safety net for high-impact events that should not depend on AI availability."""
    cats = [str(x).strip() for x in (categories or []) if str(x).strip()]
    text = " ".join([str(title or ""), str(preview or ""), " ".join(cats)]).lower()
    is_us = _looks_us(text, cats)
    suspected = _contains_any(text, _SUSPECTED_TERMS)
    terror = _contains_any(text, _TERROR_TERMS) and _contains_any(text, _ATTACK_TERMS)
    mass_attack = _contains_any(text, _MASS_ATTACK_TERMS)
    disaster = _contains_any(text, _DISASTER_TERMS)
    aviation = _contains_any(text, _AVIATION_TERMS)
    scale = _contains_any(text, _SCALE_TERMS) or _large_casualty_signal(text) or _severe_natural_signal(text)

    event_type = ""
    critical = False
    verified_for_asap = False

    if terror:
        # US terror incidents are inherently high-interest; global incidents require scale for the hard critical tier.
        critical = is_us or scale
        event_type = "us_terror" if is_us else "global_terror"
        verified_for_asap = critical and not suspected
    elif mass_attack:
        critical = is_us or scale
        event_type = "us_mass_casualty_attack" if is_us else "global_mass_casualty_attack"
        verified_for_asap = critical and not suspected
    elif aviation:
        # Passenger/aircraft crashes are treated as major when US-based or when impact language is present.
        critical = is_us or scale
        event_type = "us_aviation_disaster" if is_us else "global_aviation_disaster"
        verified_for_asap = critical and not suspected
    elif disaster:
        # Avoid pushing every small quake/storm to the front: require explicit scale/impact.
        critical = scale
        event_type = "us_major_disaster" if is_us else "global_major_disaster"
        verified_for_asap = critical and not suspected

    return {
        "critical": bool(critical),
        "critical_type": event_type,
        "critical_us": bool(critical and is_us),
        "critical_suspected": bool(critical and suspected),
        "critical_asap": bool(verified_for_asap),
        "critical_scale": bool(scale),
    }


def heuristic_score(title: str, preview: str, categories: list[str] | tuple[str, ...], settings: dict) -> dict:
    """Cheap deterministic fallback and hard-rule signal detector."""
    cats = [str(x).strip() for x in (categories or []) if str(x).strip()]
    text = " ".join([str(title or ""), str(preview or ""), " ".join(cats)]).lower()

    trump = _contains_any(text, (
        "donald trump", "president trump", "trump administration", "trump says", "trump announces", " trump ", "trump's",
    )) or text.startswith("trump ")
    breaking_kw = _contains_any(text, (
        "breaking", "just in", "developing", "urgent", "live update", "announces", "announced", "resigns", "resigned",
        "indicted", "arrested", "attack", "shooting", "explosion", "dead", "dies", "ceasefire", "executive order",
    ))
    politics = trump or _contains_any(text, (
        "white house", "congress", "senate", "house speaker", "election", "president", "governor", "supreme court",
        "republican", "democrat", "gop", "politics", "political", "administration",
    )) or any(c.casefold() in {"politics", "us politics", "white house"} for c in cats)
    sports = _contains_any(text, ("soccer", "football match", "nba", "nfl", "mlb", "nhl", "champions league", "premier league")) \
        or any(c.casefold() in {"sports", "sport", "soccer", "football"} for c in cats)
    critical = detect_critical_event(title, preview, cats)
    if critical.get("critical"):
        breaking_kw = True

    score = 48
    reason_parts: list[str] = []
    if sports:
        score -= 22
        reason_parts.append("sports/filler")
    if politics:
        score += 12
        reason_parts.append("politics")
    if trump:
        score += 18
        reason_parts.append("Trump")
    if breaking_kw:
        score += 22
        reason_parts.append("breaking signal")
    if critical.get("critical"):
        reason_parts.append(str(critical.get("critical_type") or "critical event"))
    if breaking_kw and politics:
        score += 8
    if breaking_kw and trump:
        score += 6

    score = max(0, min(100, score))
    return {
        "score": score,
        "breaking": bool(breaking_kw),
        "topic": (str(critical.get("critical_type") or "critical") if critical.get("critical")
                  else ("trump" if trump else ("politics" if politics else ("sports" if sports else "other")))),
        "reason": ", ".join(reason_parts) or "normal news",
        "confidence": 55,
        "trump": trump,
        "politics": politics,
        "sports": sports,
        **critical,
        "source": "heuristic",
    }


def _apply_hard_rules(result: dict, settings: dict, heuristic: dict) -> dict:
    out = dict(result or {})
    try:
        score = int(out.get("score", heuristic.get("score", 50)) or 0)
    except Exception:
        score = int(heuristic.get("score", 50) or 50)
    score = max(0, min(100, score))

    breaking = bool(out.get("breaking", heuristic.get("breaking", False)))
    trump = bool(heuristic.get("trump")) or str(out.get("topic") or "").lower() == "trump"
    politics = bool(heuristic.get("politics")) or str(out.get("topic") or "").lower() in {"trump", "politics", "white_house"}
    sports = bool(heuristic.get("sports")) or str(out.get("topic") or "").lower() == "sports"
    critical = bool(heuristic.get("critical"))
    critical_type = str(heuristic.get("critical_type") or "")
    critical_us = bool(heuristic.get("critical_us"))
    critical_suspected = bool(heuristic.get("critical_suspected"))
    critical_asap = bool(heuristic.get("critical_asap"))

    if bool(settings.get("priority_critical_events", True)) and critical:
        us_floor = int(settings.get("us_critical_min_score", 98) or 98)
        global_floor = int(settings.get("global_critical_min_score", 94) or 94)
        suspected_floor = int(settings.get("suspected_terror_min_score", 90) or 90)
        floor = us_floor if critical_us else global_floor
        if critical_type.endswith("terror"):
            floor = min(100, floor + (1 if critical_us else 2))
        elif "aviation" in critical_type or "mass_casualty" in critical_type:
            floor = min(100, floor + 1)
        if critical_suspected:
            floor = min(floor, suspected_floor)
            critical_asap = False
        score = max(score, floor)
        if not critical_suspected:
            breaking = True

    if bool(settings.get("priority_trump", True)) and trump:
        score = max(score, int(settings.get("trump_min_score", 82) or 82))
    if bool(settings.get("priority_breaking_politics", True)) and breaking and politics:
        score = max(score, int(settings.get("politics_breaking_min_score", 92) or 92))
    if trump and breaking:
        score = max(score, 96)
    if sports and not breaking and not critical:
        score = min(score, int(settings.get("sports_normal_max_score", 35) or 35))

    out["score"] = max(0, min(100, score))
    out["breaking"] = breaking
    out["trump"] = trump
    out["politics"] = politics
    out["sports"] = sports
    out["critical"] = critical
    out["critical_type"] = critical_type
    out["critical_us"] = critical_us
    out["critical_suspected"] = critical_suspected
    out["critical_asap"] = critical_asap
    out["topic"] = str(out.get("topic") or heuristic.get("topic") or (critical_type or "other"))[:40]
    out["reason"] = str(out.get("reason") or heuristic.get("reason") or "")[:180]
    try:
        out["confidence"] = max(0, min(100, int(out.get("confidence", heuristic.get("confidence", 50)) or 50)))
    except Exception:
        out["confidence"] = 50
    return out


def score_story(cfg: dict, settings: dict, *, title: str, preview: str, categories: list[str], created_at: str, article_url: str) -> dict:
    """Return priority metadata. Falls back to deterministic scoring on any API problem."""
    heuristic = heuristic_score(title, preview, categories, settings)
    if not bool(settings.get("ai_priority_enabled", False)):
        return _apply_hard_rules(heuristic, settings, heuristic)

    ai_cfg = cfg.get("ai") or {}
    api_key = str(ai_cfg.get("api_key") or "").strip()
    if not api_key:
        out = _apply_hard_rules(heuristic, settings, heuristic)
        out["source"] = "heuristic_no_api_key"
        out["error"] = "OpenAI API key is missing; used local priority rules."
        return out

    model = str(settings.get("ai_priority_model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    api_url = str(ai_cfg.get("api_url") or "https://api.openai.com/v1/responses").strip()
    instructions = str(settings.get("ai_priority_instructions") or DEFAULT_INSTRUCTIONS).strip()
    input_text = (
        f"Title: {title[:500]}\n"
        f"Preview: {preview[:1000]}\n"
        f"Categories: {', '.join(categories) if categories else 'unknown'}\n"
        f"Published: {created_at or 'unknown'}\n"
        f"Article URL: {article_url or 'unknown'}\n"
    )

    schema = {
        "type": "object",
        "properties": {
            "score": {"type": "integer", "minimum": 0, "maximum": 100},
            "breaking": {"type": "boolean"},
            "topic": {"type": "string"},
            "reason": {"type": "string"},
            "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
        },
        "required": ["score", "breaking", "topic", "reason", "confidence"],
        "additionalProperties": False,
    }

    try:
        payload = {
            "model": model,
            "instructions": instructions,
            "input": input_text,
            "max_output_tokens": 260,
            "store": False,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "news_priority",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        if model.lower().startswith(("gpt-5", "o1", "o3", "o4")):
            payload["reasoning"] = {"effort": "minimal"}

        response = requests.post(
            api_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            json=payload,
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()
        record_usage(data, None)
        parsed = _json_from_text(_extract_response_text(data))
        if not parsed:
            raise ValueError("AI priority response did not contain structured JSON.")
        parsed["source"] = "openai"
        return _apply_hard_rules(parsed, settings, heuristic)
    except Exception as exc:  # noqa: BLE001
        record_usage(None, str(exc))
        out = _apply_hard_rules(heuristic, settings, heuristic)
        out["source"] = "heuristic_fallback"
        out["error"] = str(exc)[:300]
        return out

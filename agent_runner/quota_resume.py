"""Quota / usage-limit detection and reset-time resolution across all 3 CLIs
(Claude Code, OpenAI Codex, Antigravity).

Pure helpers kept out of runner.py so every CLI's message shapes, permanent
billing exclusions, and timezone/window math can be unit-tested without
spawning processes.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

QUOTA_RESUME_PROMPT = (
    "Your previous turn stopped because the usage/credits limit was reached. "
    "The limit has now reset — please continue where you left off."
)

# Exact epoch timestamps (from LimitsStore, `|<epoch>`, or `Resets in XhYmZs`)
# get a modest safety cushion; minute/hour-rounded wall-clock strings (`try
# again at 1:52 AM`, `resets 11pm`) may mean 01:52:59, so wait past the whole
# minute.
EXACT_RESET_BUFFER_S = 30
ROUNDED_RESET_BUFFER_S = 65
FALLBACK_RETRY_DELAY_S = 300
MIN_RESUME_DELAY_S = 30
MAX_CONSECUTIVE_EMPTY_RESUMES = 3

MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

# Errors that mention "usage" or "limit" or "credits" but do NOT reset on a
# rolling window -- auto-resuming would just fail forever.
_PERMANENT_BILLING_SUBSTRINGS = (
    "requires usage credits",
    "out of usage credits",
    "out of usage ·",
    "credit balance too low",
    "credit balance is too low",
    "insufficient_quota",
    "monthly spend limit",
    "monthly usage limit",
    "seat type doesn't include",
    "usage is paused for your organization",
    "check your plan and billing details",
)


def _norm(text: str) -> str:
    return (text or "").replace("\u2019", "'").replace("\u2018", "'").strip()


def is_permanent_billing_error(text: str) -> bool:
    low = _norm(text).lower()
    return any(s in low for s in _PERMANENT_BILLING_SUBSTRINGS)


def is_quota_limit_error(provider_id: str, text: str) -> bool:
    """True when `text` is a temporary usage-window / rate-limit error that
    will clear after a reset, rather than an auth, billing, transport or tool
    failure."""
    norm = _norm(text)
    if not norm or is_permanent_billing_error(norm):
        return False
    low = norm.lower()

    # Claude Code:
    # - "You've hit your 5-hour limit · resets 11pm (UTC)"
    # - "You've hit your session limit · resets 3:45pm"
    # - "You've hit your weekly limit · resets Oct 23, 9am (UTC)"
    # - "You've hit your Opus limit · resets ..."
    # - "Claude AI usage limit reached|1796269800"
    if "claude ai usage limit reached" in low:
        return True
    if ("you've hit your " in low or "you've reached your " in low) and "limit" in low:
        return True

    # Codex:
    # - "You've hit your usage limit. ... or try again at 1:52 AM."
    # - "usage_limit_reached" / "rate_limit_exceeded"
    if "hit your usage limit" in low or "reached your usage limit" in low or "usage_limit_reached" in low:
        return True

    # Antigravity (agy):
    # - "Individual quota reached. ... Resets in 85h11m52s."
    # - "Third-party quota reached. ... Resets in 149h52m9s."
    # - "RESOURCE_EXHAUSTED" / "Quota exceeded"
    if "quota reached" in low or "quota exceeded" in low or "resource_exhausted" in low:
        return True

    # Generic CLI rate-limit responses carrying a retry/reset cue.
    if ("rate limit" in low or "rate_limit" in low or "rate limited" in low or "too many requests" in low or " 429" in low or low.startswith("429")):
        if "resets" in low or "try again" in low or "retry after" in low or provider_id in ("claude", "codex", "agy"):
            return True

    return False


_PIPE_EPOCH_RE = re.compile(r"usage limit reached\|(\d{9,11})", re.IGNORECASE)

# Matches e.g. "Resets in 85h11m52s", "Resets in 2d 3h", "try again in 15m 30s",
# "try again in 45 seconds", "try again in 1500ms", "try again in 2 hours".
_RELATIVE_RE = re.compile(
    r"(?:resets|try again|retry)\s+in\s+"
    r"(?:(\d+)\s*d(?:ays?)?\s*)?"
    r"(?:(\d+)\s*h(?:ours?|rs?|r)?\s*)?"
    r"(?:(\d+)\s*m(?!s\b)(?:in(?:ute)?s?)?\s*)?"
    r"(?:(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s(?:ec(?:ond)?s?)?)?)?",
    re.IGNORECASE,
)

# Matches wall-clock strings from Codex & Claude:
# - "try again at 1:52 AM"
# - "try again at Dec 5th, 2026 1:52 AM"
# - "try again on Dec 5 at 1:52 PM"
# - "resets 11pm (UTC)"
# - "resets 3:45pm (Europe/Kyiv)"
# - "resets Oct 23, 9am (UTC)"
# - "resets Oct 23 at 9:30am (UTC)"
# - "resets tomorrow at 3am"
_WALL_CLOCK_RE = re.compile(
    r"(?:try again\s+(?:at|on)|resets(?:\s+(?:at|on))?)\s+"
    r"(?:(tomorrow)\s*(?:,|\bat\b)?\s*)?"
    r"(?:([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?\s*(?:,|\bat\b)?\s*)?"
    r"(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*(am|pm)?\b"
    r"(?:\s*\(([A-Za-z0-9_./+-]+)\)|\s+(UTC|GMT))?",
    re.IGNORECASE,
)


def _resolve_tz(tz_name: str | None, now_ts: float, utc_offset_minutes: int | None):
    if tz_name:
        cleaned = tz_name.strip()
        if cleaned.upper() in ("UTC", "GMT", "Z"):
            return timezone.utc
        try:
            return ZoneInfo(cleaned)
        except ZoneInfoNotFoundError:
            pass
    if type(utc_offset_minutes) is int and -1440 < utc_offset_minutes < 1440:
        return timezone(timedelta(minutes=utc_offset_minutes))
    return datetime.fromtimestamp(now_ts).astimezone().tzinfo or timezone.utc


def parse_reset_from_text(
    text: str, now_ts: float | None = None, *, utc_offset_minutes: int | None = None
) -> tuple[float | None, bool]:
    """Extract `(resets_at_epoch, is_exact)` from a CLI error message.
    Returns `(None, False)` if the text carries no recognizable reset time."""
    if now_ts is None:
        now_ts = time.time()
    norm = _norm(text)
    if not norm:
        return None, False

    m = _PIPE_EPOCH_RE.search(norm)
    if m:
        return float(m.group(1)), True

    for m in _RELATIVE_RE.finditer(norm):
        d_s, h_s, m_s, s_s, s_unit = m.groups()
        if not any((d_s, h_s, m_s, s_s)):
            continue
        # Guard against bare numbers without any unit at all.
        if s_s and not s_unit and not any((d_s, h_s, m_s)):
            continue
        days = int(d_s or 0)
        hours = int(h_s or 0)
        minutes = int(m_s or 0)
        sec_val = float(s_s or 0)
        if s_unit and s_unit.lower().startswith("ms"):
            sec_val /= 1000.0
        elif s_unit and s_unit.lower().startswith("m") and not s_unit.lower().startswith("ms"):
            sec_val *= 60.0
        total = days * 86400 + hours * 3600 + minutes * 60 + sec_val
        if total > 0:
            return now_ts + total, True

    for m in _WALL_CLOCK_RE.finditer(norm):
        tomorrow_kw, month_str, day_str, year_str, hour_str, min_str, sec_str, ampm, tz_paren, tz_bare = m.groups()
        # Require either am/pm, a colon minute (`13:52`), a date, or a timezone
        # so random numbers after "resets" don't false-match.
        if not any((ampm, min_str, month_str, tomorrow_kw, tz_paren, tz_bare)):
            continue
        month = None
        if month_str:
            month = MONTHS.get(month_str.lower())
            if month is None:
                continue
        hour = int(hour_str)
        minute = int(min_str or 0)
        second = int(sec_str or 0)
        if ampm:
            ap = ampm.lower()
            if hour < 1 or hour > 12:
                continue
            if ap == "am":
                hour = 0 if hour == 12 else hour
            else:
                hour = 12 if hour == 12 else hour + 12
        elif hour > 23:
            continue
        if minute > 59 or second > 59:
            continue

        tz = _resolve_tz(tz_paren or tz_bare, now_ts, utc_offset_minutes)
        now_dt = datetime.fromtimestamp(now_ts, tz=tz)

        if month is not None and day_str is not None:
            year = int(year_str) if year_str else now_dt.year
            try:
                candidate = datetime(year, month, int(day_str), hour, minute, second, tzinfo=tz)
            except ValueError:
                continue
            if not year_str and candidate.timestamp() < now_ts - 86400:
                try:
                    candidate = candidate.replace(year=year + 1)
                except ValueError:
                    continue
        else:
            base_date = now_dt.date() + (timedelta(days=1) if tomorrow_kw else timedelta(days=0))
            candidate = datetime(base_date.year, base_date.month, base_date.day, hour, minute, second, tzinfo=tz)
            # Only roll to tomorrow if the clock time is clearly (>10 min) in
            # the past; "try again at 1:52 AM" arriving at 01:52:10 means this
            # very minute, not 24 hours later.
            if not tomorrow_kw and candidate.timestamp() <= now_ts - 600:
                nxt = base_date + timedelta(days=1)
                candidate = datetime(nxt.year, nxt.month, nxt.day, hour, minute, second, tzinfo=tz)

        return candidate.timestamp(), False

    return None, False


_AGY_EFFORT_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh|max)$")


def _agy_base_model(model_id: str) -> str:
    return _AGY_EFFORT_SUFFIX_RE.sub("", model_id or "")


def exhausted_window_reset(
    provider_id: str,
    model_id: str,
    limits_data: dict | None,
    pools: dict[str, str] | None = None,
    now_ts: float | None = None,
) -> float | None:
    """Latest `resets_at` among applicable exhausted windows in `limits_data`.

    If both a 5-hour and a weekly window are at 100%, resuming at the 5-hour
    mark would still hit the weekly cap -- so the maximum across exhausted
    applicable windows is when the chat can genuinely run again.
    """
    if now_ts is None:
        now_ts = time.time()
    if not isinstance(limits_data, dict):
        return None
    prov_data = limits_data.get(provider_id)
    if not isinstance(prov_data, dict):
        return None

    candidates: list[float] = []
    # Top-level rejected reset (Claude rate_limit_info.resetsAt).
    if prov_data.get("status") == "rejected" and prov_data.get("resets_at"):
        try:
            top_ts = float(prov_data["resets_at"])
            if top_ts > now_ts - 60:
                candidates.append(top_ts)
        except (TypeError, ValueError):
            pass

    raw_windows = prov_data.get("windows")
    if not isinstance(raw_windows, list):
        return max(candidates) if candidates else None

    base_model = _agy_base_model(model_id) if provider_id == "agy" else model_id
    target_pool = (pools or {}).get(f"agy:{base_model}") if provider_id == "agy" else None

    for w in raw_windows:
        if not isinstance(w, dict) or w.get("disabled"):
            continue
        win_id = str(w.get("id") or "")
        if win_id == "cloud_credits":
            continue
        if provider_id == "agy":
            group = w.get("group")
            matches_group = (target_pool is not None) and (group == target_pool)
            matches_model = win_id in (model_id, base_model) and bool(win_id)
            if not (matches_group or matches_model):
                continue

        util = w.get("utilization")
        is_exhausted = w.get("status") == "rejected"
        if util is not None:
            try:
                if float(util) >= 0.999:
                    is_exhausted = True
            except (TypeError, ValueError):
                pass
        if not is_exhausted:
            continue

        resets_at = w.get("resets_at")
        if resets_at is None:
            continue
        try:
            ts = float(resets_at)
        except (TypeError, ValueError):
            continue
        if ts > now_ts - 60:
            candidates.append(ts)

    return max(candidates) if candidates else None


def resolve_quota_resume_at(
    provider_id: str,
    model_id: str,
    error_text: str,
    limits_data: dict | None = None,
    pools: dict[str, str] | None = None,
    now_ts: float | None = None,
    *, utc_offset_minutes: int | None = None,
) -> float | None:
    """Compute the unix timestamp at which a quota-limited chat should resume,
    including safety buffer, or None if `error_text` is not a recoverable quota
    limit error."""
    if now_ts is None:
        now_ts = time.time()
    if not is_quota_limit_error(provider_id, error_text):
        return None

    text_ts, text_exact = parse_reset_from_text(error_text, now_ts=now_ts, utc_offset_minutes=utc_offset_minutes)
    lim_ts = exhausted_window_reset(provider_id, model_id, limits_data, pools=pools, now_ts=now_ts)

    text_resume = (text_ts + (EXACT_RESET_BUFFER_S if text_exact else ROUNDED_RESET_BUFFER_S)) if text_ts is not None else None
    lim_resume = (lim_ts + EXACT_RESET_BUFFER_S) if lim_ts is not None else None

    if lim_resume is not None and text_resume is not None:
        # Same window (within 10 min): prefer LimitsStore's exact epoch second,
        # unless the text names a strictly later window (e.g. a model cap not
        # listed in the standard plan windows).
        if abs((lim_ts or 0) - (text_ts or 0)) <= 600:
            chosen = lim_resume
        else:
            chosen = max(lim_resume, text_resume)
    elif lim_resume is not None:
        chosen = lim_resume
    elif text_resume is not None:
        chosen = text_resume
    else:
        chosen = now_ts + FALLBACK_RETRY_DELAY_S

    return max(chosen, now_ts + MIN_RESUME_DELAY_S)

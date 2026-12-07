"""Lecture des invitations calendrier (.ics) jointes aux mails. Code pur, sans dépendance."""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import config

# Outlook / Exchange utilisent des noms de fuseaux Windows.
WINDOWS_TZ = {
    "romance standard time": "Europe/Paris",
    "w. europe standard time": "Europe/Berlin",
    "central europe standard time": "Europe/Budapest",
    "central european standard time": "Europe/Warsaw",
    "gmt standard time": "Europe/London",
    "greenwich standard time": "Atlantic/Reykjavik",
    "utc": "UTC",
    "eastern standard time": "America/New_York",
    "central standard time": "America/Chicago",
    "mountain standard time": "America/Denver",
    "pacific standard time": "America/Los_Angeles",
}


def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


def _unescape(v: str) -> str:
    return v.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def _zone(tzid: str | None) -> ZoneInfo:
    if not tzid:
        return ZoneInfo(config.TIMEZONE)
    t = tzid.strip().strip('"')
    try:
        return ZoneInfo(t)
    except Exception:
        return ZoneInfo(WINDOWS_TZ.get(t.lower(), config.TIMEZONE))


def _parse_dt(value: str, params: dict) -> tuple[datetime | None, bool]:
    """Renvoie (date-heure dans le fuseau de Victor, journée entière ?)."""
    v = value.strip()
    try:
        if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", v):
            return datetime.strptime(v[:8], "%Y%m%d"), True
        if v.endswith("Z"):
            dt = datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=ZoneInfo("UTC"))
        else:
            dt = datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=_zone(params.get("TZID")))
        return dt.astimezone(ZoneInfo(config.TIMEZONE)).replace(tzinfo=None), False
    except ValueError:
        return None, False


def _mail(v: str) -> str:
    return re.sub(r"^mailto:", "", v.strip(), flags=re.I).lower()


def parse(text: str) -> dict | None:
    """Premier événement d'un fichier .ics : titre, dates, lieu, organisateur, UID, méthode (REQUEST/CANCEL)."""
    method, ev, inside = "", {}, False
    for line in _unfold(text):
        if ":" not in line:
            continue
        head, value = line.split(":", 1)
        name, *ps = head.split(";")
        name = name.upper()
        params = {}
        for p in ps:
            if "=" in p:
                k, val = p.split("=", 1)
                params[k.upper()] = val
        if name == "METHOD":
            method = value.strip().upper()
        elif name == "BEGIN" and value.strip().upper() == "VEVENT":
            inside = True
        elif name == "END" and value.strip().upper() == "VEVENT":
            break
        elif inside:
            if name in ("DTSTART", "DTEND"):
                ev[name] = _parse_dt(value, params)
            elif name in ("SUMMARY", "LOCATION", "UID", "STATUS"):
                ev[name] = _unescape(value).strip()
            elif name == "ORGANIZER":
                ev["ORGANIZER"] = (_unescape(params.get("CN", "")).strip('"'), _mail(value))
            elif name == "ATTENDEE":
                ev.setdefault("ATTENDEES", []).append(_mail(value))
    start, all_day = ev.get("DTSTART", (None, False))
    if not start or not ev.get("UID"):
        return None
    end = ev.get("DTEND", (None, False))[0]
    if end is None:
        end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
    org_name, org_mail = ev.get("ORGANIZER", ("", ""))
    return {
        "uid": ev["UID"][:300],
        "method": method or "REQUEST",
        "title": (ev.get("SUMMARY") or "Événement")[:120],
        "start": start.strftime("%Y-%m-%d" if all_day else "%Y-%m-%dT%H:%M"),
        "end": end.strftime("%Y-%m-%d" if all_day else "%Y-%m-%dT%H:%M"),
        "all_day": all_day,
        "location": (ev.get("LOCATION") or None) and ev["LOCATION"][:150],
        "organizer": org_name[:80] or org_mail,
        "organizer_email": org_mail,
        "attendees": ev.get("ATTENDEES", [])[:50],
        "cancelled": method == "CANCEL" or ev.get("STATUS", "").upper() == "CANCELLED",
    }


def fmt(inv: dict) -> str:
    jours = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]
    if inv["all_day"]:
        s = datetime.strptime(inv["start"], "%Y-%m-%d")
        e = datetime.strptime(inv["end"], "%Y-%m-%d") - timedelta(days=1)
        out = f"{jours[s.weekday()]} {s:%d/%m}" + (f" → {jours[e.weekday()]} {e:%d/%m}" if e > s else "") + " (journée)"
    else:
        s = datetime.strptime(inv["start"], "%Y-%m-%dT%H:%M")
        e = datetime.strptime(inv["end"], "%Y-%m-%dT%H:%M")
        out = f"{jours[s.weekday()]} {s:%d/%m} {s:%H:%M}–" + (f"{e:%H:%M}" if e.date() == s.date() else f"{jours[e.weekday()]} {e:%d/%m} {e:%H:%M}")
    return out + (f" · {inv['location']}" if inv.get("location") else "")

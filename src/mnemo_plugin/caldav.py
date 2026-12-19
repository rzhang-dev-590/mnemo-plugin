"""iCalendar text and a one-way mirror to a Nextcloud calendar (CalDAV). Used by the deadline tools; nothing here talks
to mnemo or to the model.

Environment: NEXTCLOUD_URL, NEXTCLOUD_USER, NEXTCLOUD_APP_PASSWORD (an app password, Settings > Security), and
optionally NEXTCLOUD_CALENDAR (default "personal"), NEXTCLOUD_LOGIN (the name to sign in with when it differs from the
user id, e.g. an e-mail address) and NEXTCLOUD_USER_AGENT (some reverse proxies answer 403 to Python's default).
"""
from __future__ import annotations

import base64
import datetime as dt
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from .kit import env, utcnow


class CalError(Exception):
    pass


def esc(s: str) -> str:
    return str(s).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def fold(line: str) -> str:
    """RFC 5545 line folding: at most 75 octets per line, never inside a multi-byte character."""
    parts, cur, n, limit = [], "", 0, 73
    for ch in line:
        b = len(ch.encode("utf-8"))
        if n + b > limit:
            parts.append(cur)
            cur, n, limit = ch, b, 72
        else:
            cur, n = cur + ch, n + b
    parts.append(cur)
    return "\r\n ".join(parts)


def duration(minutes: int) -> str:
    """Minutes (negative = before the start) as an iCalendar DURATION."""
    sign, m = ("-" if minutes < 0 else ""), abs(minutes)
    days, hours, mins = m // 1440, (m % 1440) // 60, m % 60
    out = sign + "P" + (f"{days}D" if days else "")
    if hours or mins or not days:
        out += "T" + (f"{hours}H" if hours else "") + (f"{mins}M" if mins else "") + ("0S" if not (hours or mins) else "")
    return out


def vevent(it: dict, tz: str, alarm_hm: tuple[int, int], repeat_text: str = "") -> list[str]:
    """One deadline item as VEVENT lines: all-day, or one hour long when it has a time; alarms at the same "N days before"."""
    now = utcnow().strftime("%Y%m%dT%H%M%SZ")
    day = dt.date.fromisoformat(it["date"])
    lines = ["BEGIN:VEVENT", f"UID:deadline-{it['id']}@mnemo", f"DTSTAMP:{now}", f"LAST-MODIFIED:{now}"]
    timed = bool(it.get("time"))
    if timed:
        hh, mm = int(it["time"][:2]), int(it["time"][3:])
        start = dt.datetime.combine(day, dt.time(hh, mm), tzinfo=ZoneInfo(tz)).astimezone(dt.timezone.utc)
        lines += [f"DTSTART:{start:%Y%m%dT%H%M%SZ}", f"DTEND:{start + dt.timedelta(hours=1):%Y%m%dT%H%M%SZ}"]
    else:
        lines += [f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{day + dt.timedelta(days=1):%Y%m%d}"]
    amount = f"金额 {it.get('currency', '')} {it['amount']}".replace("  ", " ") if it.get("amount") else ""
    desc = [x for x in (it.get("note"), amount, repeat_text) if x]
    lines += [f"SUMMARY:{esc('[' + it['category'] + '] ' + it['title'])}", f"CATEGORIES:{esc(it['category'])}"]
    if desc:
        lines.append(f"DESCRIPTION:{esc('；'.join(desc))}")
    ah, am = alarm_hm
    for n in sorted(set(it.get("remind", [])), reverse=True):
        # all-day events start at 00:00: aim the alarm at the time of the daily digest
        trig = (duration(-n * 1440) if n else duration(-60)) if timed else duration(-(n * 1440 - (ah * 60 + am)))
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{esc(it['title'])}", f"TRIGGER:{trig}", "END:VALARM"]
    lines.append("END:VEVENT")
    return lines


def vcalendar(items: list[dict], tz: str, alarm_hm: tuple[int, int], repeat_text=lambda it: "") -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//mnemo-plugin deadlines//EN", "CALSCALE:GREGORIAN"]
    for it in items:
        lines += vevent(it, tz, alarm_hm, repeat_text(it))
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(x) for x in lines) + "\r\n"


_UID = re.compile(r"^deadline-(\d+)@mnemo$")


def remote_dates(ics: str, tz: str) -> dict[int, str]:
    """{item id: date} for the events of this plugin found in an exported calendar."""
    text = re.sub(r"\r?\n[ \t]", "", ics)
    out: dict[int, str] = {}
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, flags=re.S):
        uid = re.search(r"^UID:(.*)$", block, flags=re.M)
        start = re.search(r"^DTSTART([^:\r\n]*):(\d{8})(?:T(\d{6})(Z?))?", block, flags=re.M)
        m = _UID.match(uid.group(1).strip()) if uid else None
        if not (m and start):
            continue
        day = dt.datetime.strptime(start.group(2), "%Y%m%d").date()
        if start.group(3) and start.group(4):          # a UTC time: the date as the user sees it
            t = dt.datetime.strptime(start.group(2) + start.group(3), "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)
            day = t.astimezone(ZoneInfo(tz)).date()
        out[int(m.group(1))] = day.isoformat()
    return out


def diff_lines(items: list[dict], ics: str, tz: str) -> list[str]:
    """Where the remote calendar and the list disagree (a date edited in Nextcloud, an event deleted there)."""
    remote = remote_dates(ics, tz)
    lines = []
    for it in items:
        if it["status"] != "open" or it.get("cal") != "ok":
            continue
        if it["id"] not in remote:
            lines.append(f"- #{it['id']} 《{it['title']}》：日历里已经没有这一条了（这里是 {it['date']}）")
        elif remote[it["id"]] != it["date"]:
            lines.append(f"- #{it['id']} 《{it['title']}》：日历里是 {remote[it['id']]}，这里是 {it['date']}")
    if not lines:
        return []
    return ["⚠️ Nextcloud 日历和这里不一致（这里的会覆盖日历；日历里的原样已存进上面的备份，要采用日历的请告诉我）："] + lines


@dataclass
class Nextcloud:
    base: str
    export: str
    login: str
    password: str
    calendar: str

    @classmethod
    def from_env(cls) -> "Nextcloud | None":
        url = env("NEXTCLOUD_URL").rstrip("/")
        user, pw = env("NEXTCLOUD_USER"), env("NEXTCLOUD_APP_PASSWORD")
        if not (url and user and pw):
            return None
        cal = env("NEXTCLOUD_CALENDAR", "personal")
        base = f"{url}/remote.php/dav/calendars/{urllib.parse.quote(user)}/{urllib.parse.quote(cal)}/"
        return cls(base=base, export=base.rstrip("/") + "?export", login=env("NEXTCLOUD_LOGIN", user), password=pw, calendar=cal)

    def _headers(self) -> dict:
        ua = env("NEXTCLOUD_USER_AGENT", "Mozilla/5.0 (compatible; mnemo-plugin-deadlines)")
        return {"Authorization": "Basic " + base64.b64encode(f"{self.login}:{self.password}".encode()).decode(), "User-Agent": ua}

    def _fail(self, code: int, method: str) -> None:
        if code in (401, 403):
            raise CalError("Nextcloud 认证失败（检查 NEXTCLOUD_LOGIN/NEXTCLOUD_USER 和应用密码；403 可能是代理拒绝了请求头，见 NEXTCLOUD_USER_AGENT）")
        if code == 404 and method in ("PUT", "GET"):
            raise CalError(f"Nextcloud 里没有名为 {self.calendar} 的日历（检查 NEXTCLOUD_CALENDAR）")
        if code >= 300 and not (method == "DELETE" and code == 404):
            raise CalError(f"Nextcloud 返回 {code}")

    def put(self, item_id: int, body: bytes) -> None:
        self._dav("PUT", item_id, body)

    def delete(self, item_id: int) -> None:
        self._dav("DELETE", item_id)

    def _dav(self, method: str, item_id: int, body: bytes | None = None) -> None:
        req = urllib.request.Request(f"{self.base}deadline-{item_id}.ics", data=body, method=method,
                                     headers={**self._headers(), "Content-Type": "text/calendar; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise CalError(f"连不上 Nextcloud：{getattr(e, 'reason', e)}") from None
        self._fail(code, method)

    def pull(self) -> bytes:
        """The whole calendar as .ics (used as a backup before every change)."""
        req = urllib.request.Request(self.export, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read(20 << 20)
        except urllib.error.HTTPError as e:
            self._fail(e.code, "GET")
            raise CalError(f"Nextcloud 返回 {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise CalError(f"连不上 Nextcloud：{getattr(e, 'reason', e)}") from None
        if not data.lstrip().startswith(b"BEGIN:VCALENDAR"):
            raise CalError("Nextcloud 返回的不是日历数据（检查 NEXTCLOUD_URL）")
        return data

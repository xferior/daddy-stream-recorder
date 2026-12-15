"""Scrape the thedaddy.li schedule page into structured events.

Markup (server-rendered):

  <div class="schedule__day">
    <div class="schedule__dayTitle">Monday 07th Dec 2026 - Schedule Time UK GMT</div>
    <div class="schedule__category">
      <div class="schedule__catHeader"><div class="card__meta">CATEGORY</div></div>
      <div class="schedule__categoryBody">
        <div class="schedule__event">
          <div class="schedule__eventHeader" ...>
            <span class="schedule__time" data-time="01:15">01:15</span>
            <span class="schedule__eventTitle">TITLE</span>
          </div>
          <div class="schedule__channels">
            <a href="/watch.php?id=N" title="Channel">Channel</a>
            <a href="/watchextra.php?id=N">...</a>
          </div>
        </div>
        ...

Times are the site's "UK GMT" — interpreted as Europe/London wall time and
converted to aware datetimes for scheduling.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

SITE_TZ = ZoneInfo("Europe/London")

_DAY_RE = re.compile(
    r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+"
    r"(\d+)(?:st|nd|rd|th)\s+(\w+)\s+(\d{4})"
)
_MONTHS = {
    m: i for i, m in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
         "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)
}
_CHANNEL_HREF_RE = re.compile(
    r"(?:watch\.php\?id=|watchextra\.php\?id=|stream-)(\d+)"
)


@dataclass
class ChannelOption:
    channel_id: str
    name: str
    href: str   # /watch.php?id=N, /watchextra.php?id=N, /stream/stream-N.php


@dataclass
class Event:
    day_title: str
    category: str
    time_hhmm: str
    title: str
    channels: list[ChannelOption] = field(default_factory=list)

    @property
    def start_utc(self) -> datetime | None:
        m = _DAY_RE.search(self.day_title)
        t = re.match(r"(\d{1,2}):(\d{2})", self.time_hhmm)
        if not m or not t:
            return None
        mon = _MONTHS.get(m.group(2)[:3])
        if not mon:
            return None
        hh, mm = int(t.group(1)), int(t.group(2))
        local = datetime(
            int(m.group(3)), mon, int(m.group(1)), hh, mm, tzinfo=SITE_TZ,
        )
        # The site lists a broadcast day, not a calendar day: times in
        # 00:00-05:59 air the *next* morning (US late-night/evening games
        # land here). Roll those to the following date.
        if hh < 6:
            local = local.replace(day=local.day) + timedelta(days=1)
        return local.astimezone(timezone.utc)

    @property
    def key(self) -> str:
        return f"{self.day_title}|{self.time_hhmm}|{self.title}"

    def matches(self, rules: list[str]) -> bool:
        hay = f"{self.category} | {self.title}".lower()
        return any(r.lower() in hay for r in rules)


class ScheduleParser(HTMLParser):
    """Depth-tracking parser: keeps a stack so we know exactly when an
    event block and its channels div end."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.events: list[Event] = []
        self._day = ""
        self._category = ""
        self._ev: Event | None = None
        self._capture: str | None = None  # day | meta | time | title
        self._buf: list[str] = []
        # stack of "markers" for opened <div>s we care about
        self._div_stack: list[str] = []
        self._in_channels = False

    @staticmethod
    def _cls(attrs) -> str:
        return dict(attrs).get("class", "")

    def handle_starttag(self, tag, attrs):
        cls = self._cls(attrs)
        ad = dict(attrs)

        if tag == "div":
            marker = ""
            if "schedule__dayTitle" in cls:
                marker, self._capture, self._buf = "x", "day", []
            elif "card__meta" in cls:
                marker, self._capture, self._buf = "x", "meta", []
            elif "schedule__eventHeader" in cls:
                marker = "eventheader"
            elif "schedule__channels" in cls:
                marker = "channels"
                self._in_channels = True
            elif "schedule__event" in cls:
                marker = "event"
                self._ev = Event(self._day, self._category, "", "")
                self.events.append(self._ev)
            self._div_stack.append(marker)
        elif tag == "span" and self._ev is not None:
            if "schedule__time" in cls:
                self._ev.time_hhmm = ad.get("data-time", "")
                self._capture, self._buf = "time", []
            elif "schedule__eventTitle" in cls:
                self._capture, self._buf = "title", []
        elif tag == "a" and self._in_channels and self._ev is not None:
            href = ad.get("href", "")
            m = _CHANNEL_HREF_RE.search(href)
            if m:
                self._ev.channels.append(
                    ChannelOption(m.group(1), ad.get("title", ""), href)
                )

    def handle_endtag(self, tag):
        if tag == "div":
            marker = self._div_stack.pop() if self._div_stack else ""
            if self._capture == "day":
                self._day = " ".join("".join(self._buf).split())
            elif self._capture == "meta":
                self._category = " ".join("".join(self._buf).split())
            if marker == "channels":
                self._in_channels = False
            elif marker == "event":
                self._ev = None
        elif tag == "span":
            if self._capture == "time" and self._ev and not self._ev.time_hhmm:
                self._ev.time_hhmm = "".join(self._buf).strip()
            elif self._capture == "title" and self._ev:
                self._ev.title = " ".join("".join(self._buf).split())
            if self._capture in ("time", "title"):
                self._capture = None

    def handle_data(self, data):
        if self._capture:
            self._buf.append(data)


def parse_schedule(html: str) -> list[Event]:
    p = ScheduleParser()
    p.feed(html)
    p.close()
    return [e for e in p.events if e.title]


async def fetch_schedule(cfg) -> list[Event]:
    """Fetch the full schedule index (all categories, all listed days)."""
    from curl_cffi.requests import AsyncSession

    async with AsyncSession(impersonate="chrome146") as s:
        resp = await s.get(
            f"{cfg.base_url}/index.php",
            headers={
                "referer": cfg.base_url + "/",
                "user-agent": cfg.user_agent,
            },
            timeout=20,
        )
        resp.raise_for_status()
    return parse_schedule(resp.text)

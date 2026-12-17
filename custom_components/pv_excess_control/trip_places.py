"""Pure place resolution and trip chains for the trip planner (no HA imports).

Events become places from coordinates in the text, the owner's alias table, a zone name or the place memory.
Only coordinates ever leave this module (for the route service); titles and addresses are never stored or logged.
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

HOME = "home"
HOME_RADIUS_KM = 0.25
ESTIMATE_FACTOR = 1.4  # road km from straight-line km when the route service cannot answer (never too low)
ESTIMATE_KMH = 50.0
HOME_STOP_MIN_H = 1.0  # between two events the car goes home only for at least this long, and longer than the drives
_NUM = r"-?[0-9]{1,3}[.][0-9]+"
_COORD_RE = re.compile(rf"({_NUM})[ ]*,[ ]*({_NUM})")
_DESC_COORD_RE = re.compile(r"(?<![0-9.])(-?[0-9]{1,2}[.][0-9]{4,})[ ]*,[ ]*(-?[0-9]{1,3}[.][0-9]{4,})")
_LINK_RE = re.compile(r"https?://")
_MEETING_HOSTS = ("zoom.us", "teams.microsoft", "teams.live", "meet.google", "webex.com")
_MEETING_RE = re.compile(
    r"\b(?:webex|microsoft teams|google meet|(?:teams|zoom)[ -]?(?:meeting|call|besprechung|konferenz|webinar))\b"
    r"|^(?:teams|zoom)$"
)
_MEETING_WORDS = frozenset(
    "microsoft teams zoom webex google meet meeting besprechung call video online link join beitreten via on".split()
)
_MEMORY_RE = re.compile(rf"(?:^|;)([0-9a-f]{{10}})=(?:({_NUM}),({_NUM})(a?)|(z))(?=;|$)")

KIND_TRIP = "trip"
KIND_ALL_DAY = "all_day"
KIND_ONLINE = "online"
KIND_NO_PLACE = "no_place"
KIND_UNLOCATED = "unlocated"


@dataclass(frozen=True)
class RawEvent:
    """A calendar event as read: naive local times; ``start``/``end`` are None for all-day events."""

    start: datetime | None
    end: datetime | None
    location: str = ""
    description: str = ""


@dataclass(frozen=True)
class Zone:
    name: str
    lat: float
    lon: float
    radius_km: float = 0.0
    is_home: bool = False


@dataclass(frozen=True)
class PlaceBook:
    """What the resolver knows: home, zones, the owner's alias table and the place memory."""

    home: tuple[float, float] | None
    zones: tuple[Zone, ...] = ()
    aliases: tuple[tuple[str, str], ...] = ()  # (lowercase key, "lat,lon")
    memory: str = ""  # "<hash>=lat,lon[a];<hash>=z;..."


@dataclass(frozen=True)
class Located:
    kind: str
    start: datetime | None = None
    end: datetime | None = None
    token: str = ""  # HOME or "lat,lon" with 4 decimals
    approx: bool = False  # the place memory holds only a town-level position


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def _sha(text: str, n: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:n]


def normalise(text: str) -> str:
    """Lowercase, whitespace collapsed, trailing ' ,;.' stripped, at most 200 chars (the key behind the memory)."""
    return " ".join(text.lower().split()).rstrip(" ,;.")[:200]


def address_hash(text: str) -> str:
    return _sha("tp-geo|" + normalise(text), 10)


def leg_hash(a: str, b: str) -> str:
    """Cache key of a leg: symmetric in its two tokens, only a short hash."""
    return _sha(">".join(sorted((a, b))), 8)


def _valid(lat: float, lon: float) -> bool:
    return abs(lat) <= 90 and abs(lon) <= 180


def _fmt(lat: float, lon: float) -> str:
    return f"{lat:.4f},{lon:.4f}"


def _coords(text: str, regex: re.Pattern) -> tuple[float, float] | None:
    match = regex.search(text)
    if not match:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    return (lat, lon) if _valid(lat, lon) else None


def _from_alias(loc: str, aliases: tuple[tuple[str, str], ...]) -> tuple[float, float] | None:
    for key, value in aliases:
        if key and re.search(rf"(?<![^\W_]){re.escape(key)}(?![^\W_])", loc):
            found = _coords(value, _COORD_RE)
            if found:
                return found
    return None


def _from_zone(loc: str, zones: tuple[Zone, ...]) -> tuple[float, float] | None:
    for z in zones:
        named = len(z.name) >= 3 and (loc == z.name or (not z.is_home and loc.startswith(z.name + ",")))
        if named and _valid(z.lat, z.lon):
            return z.lat, z.lon
    return None


def _from_memory(loc: str, memory: str) -> tuple[tuple[float, float] | None, bool]:
    """(coordinates, approximate). A failed lookup ('z') and no entry both give (None, False)."""
    key = address_hash(loc)
    for match in _MEMORY_RE.finditer(memory):
        if match.group(1) == key and match.group(5) is None:
            return (float(match.group(2)), float(match.group(3))), match.group(4) == "a"
    return None, False


def _without_links(loc: str) -> str:
    """The location without its links, word by word (linear in the length of the text)."""
    words = ("" if any(h in w for h in _MEETING_HOSTS) else _LINK_RE.split(w, maxsplit=1)[0] for w in loc.split())
    return " ".join(w for w in words if w).strip(" ,;")


def _is_online(loc: str, text: str) -> bool:
    """A known meeting service, or any other link with nothing else. A map link is a place that could not be read."""
    if any(h in loc for h in _MEETING_HOSTS) or _MEETING_RE.search(text):
        return True
    return "maps" not in loc and text != loc and all(w in _MEETING_WORDS for w in re.findall(r"[^\W_]+", text))


def resolve(event: RawEvent, book: PlaceBook) -> Located:
    """Classify one event and give its place token (HOME, "lat,lon") when it is a located trip."""
    if event.start is None or event.end is None:
        return Located(KIND_ALL_DAY)
    loc = (event.location or "").lower().strip()
    desc_ll = _coords(event.description or "", _DESC_COORD_RE)
    if not loc and desc_ll is None:
        return Located(KIND_NO_PLACE, event.start, event.end)
    linked = "http" in loc or any(h in loc for h in _MEETING_HOSTS)
    text = _without_links(loc) if linked else loc
    # Loose "lat,lon" only when it is the whole text; inside other text it needs 4 decimals ("level 4.2, 3.1").
    ll = _coords(loc, _DESC_COORD_RE) or (_coords(loc, _COORD_RE) if _COORD_RE.fullmatch(loc) else None)
    online = bool(loc) and ll is None and _is_online(loc, text)
    if online:
        desc_ll = None
    ll = ll or desc_ll or _from_alias(text, book.aliases) or _from_zone(text, book.zones)
    approx = False
    from_memory = False
    if ll is None and text not in ("home", "casa"):
        ll, approx = _from_memory(loc, book.memory)
        if ll is None and text != loc:
            ll, approx = _from_memory(text, book.memory)
        from_memory = ll is not None
    if ll is None:
        if text in ("home", "casa"):
            return Located(KIND_TRIP, event.start, event.end, HOME)
        return Located(KIND_ONLINE if online else KIND_UNLOCATED, event.start, event.end)
    if book.home is not None and haversine_km(book.home, ll) < HOME_RADIUS_KM:
        return Located(KIND_TRIP, event.start, event.end, HOME)
    token = _fmt(*ll)
    if from_memory:
        for z in book.zones:
            if not z.is_home and z.radius_km > 0 and haversine_km((z.lat, z.lon), ll) < z.radius_km:
                token = _fmt(z.lat, z.lon)
                break
    return Located(KIND_TRIP, event.start, event.end, token, approx)


def parse_alias_table(text: str) -> tuple[tuple[str, str], ...]:
    """``alias=lat,lon;alias=lat,lon`` into ((alias, "lat,lon"), ...), lowercase, empty keys dropped."""
    pairs = []
    for item in (text or "").lower().split(";"):
        key, sep, value = item.partition("=")
        if sep and key.strip() and "=" not in value:
            pairs.append((key.strip(), value.strip()))
    return tuple(pairs)


@dataclass
class Lane:
    events: list[Located] = field(default_factory=list)

    @property
    def end(self) -> datetime:
        return self.events[-1].end


def assign_lanes(trips: list[Located]) -> list[Lane]:
    """Overlapping events cannot be one chain: each goes to the first lane that is free at its start."""
    lanes: list[Lane] = []
    for trip in sorted(trips, key=lambda t: (t.start, t.end)):
        for lane in lanes:
            if lane.end <= trip.start:
                lane.events.append(trip)
                break
        else:
            lanes.append(Lane([trip]))
    return lanes


def estimate_leg(a: str, b: str, home: tuple[float, float]) -> tuple[float, float]:
    """(km, minutes) of a leg from the straight line."""
    def coords(token: str) -> tuple[float, float]:
        if token == HOME:
            return home
        lat, lon = token.split(",")
        return float(lat), float(lon)

    km = haversine_km(coords(a), coords(b)) * ESTIMATE_FACTOR
    return km, km / ESTIMATE_KMH * 60


def with_home_stops(lane: Lane, at_home: list[Located], home: tuple[float, float]) -> Lane:
    """The lane with a HOME stop in every gap the car spends at home, so its km and its home hours agree.

    The car goes home when an event at home lies in the gap, or when the time left there is at least an hour and
    longer than the two drives. Otherwise it stays out and nothing in the gap counts as home.
    ponytail: a rule of thumb on straight-line estimates, so it costs no route lookups.
    """
    events: list[Located] = []
    for current, after in zip(lane.events, [*lane.events[1:], None]):
        events.append(current)
        if after is None:
            break
        drive_h = (estimate_leg(current.token, HOME, home)[1] + estimate_leg(HOME, after.token, home)[1]) / 60
        stay = after.start - current.end - timedelta(hours=drive_h)
        planned = any(e.start >= current.end and e.end <= after.start for e in at_home)
        if planned or stay >= timedelta(hours=max(HOME_STOP_MIN_H, drive_h)):
            events.append(Located(KIND_TRIP, current.end, after.start, HOME))
    return Lane(events)


def lane_legs(lane: Lane, start: str = HOME) -> list[tuple[str, str]]:
    """start -> e1 -> ... -> en -> home, skipping legs between equal consecutive places."""
    stops = [start, *[e.token for e in lane.events], HOME]
    return [(a, b) for a, b in zip(stops, stops[1:]) if a != b]

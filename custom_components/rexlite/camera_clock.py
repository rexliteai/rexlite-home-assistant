"""A camera's clock over ONVIF: what its picture shows, and setting it right.

The time printed on the picture is the camera's *local* time: its UTC clock
moved by its own time zone. A camera whose zone was never set, or that could
not read the zone it was sent, prints UTC while its UTC clock is exact, so
``UTCDateTime`` alone hides the fault. The hub therefore reads
``LocalDateTime`` too, and after writing a zone it reads the camera again:
only the camera's own local time proves the zone took.

ONVIF asks for a POSIX TZ string, where UTC+8 is written ``-8``. Cameras
differ in the spellings they accept, and one that cannot read a spelling
often answers without a fault and keeps the zone it had. Some read the sign
the everyday way and land in the mirrored zone. So a zone is written in one
spelling after another until the camera's local time is right, and what the
camera shows after each write chooses the next.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from .camera_probe import CameraError, OnvifClient, _first, _int, _text

DEVICE_NS = "http://www.onvif.org/ver10/device/wsdl"
DEFAULT_ZONE = "Asia/Taipei"
# Each spelling costs a write and up to two reads; six stay within seconds.
MAX_SPELLINGS = 6
MAX_TZ_CHARS = 40
# The cloud waits 55 s for a camera command. A slow camera gets no further
# spelling once this long has gone into them, so its answer still arrives.
BUDGET_SECONDS = 20.0
_monotonic = time.monotonic
# Real zones run from UTC-12 to UTC+14.
_OFFSETS = range(-12 * 60, 14 * 60 + 1)
_TZ = re.compile(
    r"(?P<name><[^>]+>|[A-Za-z]+)(?P<sign>[+-]?)(?P<hours>\d{1,2})"
    r"(?P<minutes>:\d{2})?(?P<seconds>:\d{2})?(?P<rest>.*)",
    re.DOTALL,
)
_DATE_TIME = (
    ("Date", "Year"),
    ("Date", "Month"),
    ("Date", "Day"),
    ("Time", "Hour"),
    ("Time", "Minute"),
    ("Time", "Second"),
)


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_ZONE)
    except (ValueError, KeyError, OSError):
        return ZoneInfo(DEFAULT_ZONE)


def offset_minutes(name: str | None, now: datetime | None = None) -> int:
    """Minutes east of UTC in a zone right now: ``Asia/Taipei`` → 480."""

    offset = (now or datetime.now(UTC)).astimezone(_zone(name)).utcoffset()
    return int(offset.total_seconds() // 60) if offset else 0


def _abbreviation(name: str | None, now: datetime | None = None) -> str:
    """The zone's own short name (``CST``), or "" when it has only a number."""

    short = (now or datetime.now(UTC)).astimezone(_zone(name)).tzname() or ""
    return short if short.isascii() and short.isalpha() and len(short) >= 3 else ""


def _spell(
    name: str,
    minutes: int,
    *,
    posix: bool = True,
    width: int = 1,
    colon: bool = False,
    seconds: bool = False,
    tail: str = "",
) -> str:
    """One spelling of an offset. ``posix``: UTC+8 is ``-8``; else ``+8``."""

    east = minutes >= 0
    sign = ("-" if east else "+") if posix else ("+" if east else "-")
    hours, rest = divmod(abs(minutes), 60)
    text = f"{name}{sign}{hours:0{width}d}"
    if rest or colon or seconds:
        text += f":{rest:02d}"
    if seconds:
        text += ":00"
    return text + tail


def posix_tz(name: str | None, now: datetime | None = None) -> str:
    """ONVIF wants a POSIX TZ: ``Asia/Taipei`` → ``UTC-8`` (signs are inverted)."""

    return _spell("UTC", offset_minutes(name, now))


def _reads_posix(reported: str, shown: int | None) -> bool | None:
    """Whether the camera writes its own zone the POSIX way.

    Told by setting the zone it reports beside the offset its local time
    really has: ``GMT-8GMT`` at UTC+8 is POSIX, ``GMT+08:00`` at UTC+8 is the
    everyday sign. None when either is missing, zero, or they disagree.
    """

    match = _TZ.fullmatch(reported.strip())
    if not match or not shown:
        return None
    named = int(match["hours"]) * 60
    if match["minutes"]:
        named += int(match["minutes"][1:])
    if match["sign"] != "-":
        named = -named  # POSIX: no sign or "+" is west of UTC.
    if named and named == shown:
        return True
    if named and -named == shown:
        return False
    return None


def mirrored(reported: str, minutes: int, *, posix: bool = True) -> str | None:
    """The camera's own spelling at another offset: ``GMT+0GMT`` → ``GMT-8GMT``.

    A camera reads back what it writes itself. Daylight saving rules are
    dropped: they belong to the zone the camera had, not to the hub's.
    """

    match = _TZ.fullmatch(reported.strip())
    if not match:
        return None
    tail = match["rest"]
    text = _spell(
        match["name"],
        minutes,
        posix=posix,
        width=len(match["hours"]),
        colon=bool(match["minutes"]),
        seconds=bool(match["seconds"]),
        tail="" if "," in tail else tail,
    )
    return text if len(text) <= MAX_TZ_CHARS else None


def tz_spellings(
    minutes: int,
    reported: str = "",
    shown: int | None = None,
    abbreviation: str = "",
) -> list[str]:
    """Spellings of one offset to write in turn, the likeliest first.

    ``reported`` and ``shown`` are the zone the camera reports and the offset
    its local time has now. When they tell which way the camera writes the
    sign, its own spelling goes first and only spellings with that sign
    follow: the other sign would put it in the mirrored zone. Otherwise
    ``UTC-8`` goes first, which is what every version before 0.1.72 wrote and
    the only one a camera gets when its local time cannot be read back.
    """

    reads_posix = _reads_posix(reported, shown)
    posix = [
        _spell("UTC", minutes),
        _spell(abbreviation, minutes) if abbreviation else None,
        _spell("GMT", minutes),
        _spell("GMT", minutes, width=2, colon=True),
    ]
    # Cameras that read the sign the everyday way (UTC+8 is "+08:00").
    everyday = [
        _spell("UTC", minutes, posix=False, width=2, colon=True),
        _spell("GMT", minutes, posix=False, width=2, colon=True),
    ]
    if reads_posix is None:
        ordered = [
            posix[0],
            mirrored(reported, minutes),
            *posix[1:],
            mirrored(reported, minutes, posix=False),
            *everyday,
        ]
    elif reads_posix:
        ordered = [mirrored(reported, minutes), *posix]
    else:
        ordered = [
            mirrored(reported, minutes, posix=False),
            *everyday,
            _spell("UTC", minutes, posix=False),
            _spell("GMT", minutes, posix=False),
        ]
    return list(dict.fromkeys(text for text in ordered if text))[:MAX_SPELLINGS]


def _moment(node: Any) -> datetime | None:
    """A ``tt:DateTime`` as a naive datetime; None when incomplete."""

    if node is None:
        return None
    values = [_int(_text(node, *path)) for path in _DATE_TIME]
    if any(value is None for value in values):
        return None
    try:
        return datetime(*values)  # type: ignore[arg-type,misc]
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class Reading:
    """``GetSystemDateAndTime``: the camera's UTC clock and its local time."""

    ntp: bool
    time_zone: str
    utc: datetime | None  # naive, in UTC
    local: datetime | None  # naive: the time printed on the picture

    @property
    def offset(self) -> int | None:
        """Minutes the camera's local time is east of its own UTC clock."""

        if self.utc is None or self.local is None:
            return None
        minutes = round((self.local - self.utc).total_seconds() / 60)
        return minutes if minutes in _OFFSETS else None


async def read_clock(client: OnvifClient) -> Reading:
    """Read the camera's clock; later requests are signed with its time."""

    action = f"{DEVICE_NS}/GetSystemDateAndTime"
    body = "<tds:GetSystemDateAndTime/>"
    try:
        root = await client.call(client.device_url, action, body)
    except CameraError as err:
        if err.code != "camera_auth_failed":
            raise
        # The token carried the time the camera had before its clock was set.
        root = await client.call(client.device_url, action, body, auth=False)
    reading = Reading(
        ntp=_text(root, "DateTimeType").upper() == "NTP",
        time_zone=_text(root, "TimeZone", "TZ"),
        utc=_moment(_first(root, "UTCDateTime")),
        local=_moment(_first(root, "LocalDateTime")),
    )
    if reading.utc is not None:
        client.offset = reading.utc.replace(tzinfo=UTC) - datetime.now(UTC)
    return reading


async def _write(client: OnvifClient, ntp: bool, spelling: str) -> None:
    zone = f"<tds:TimeZone><tt:TZ>{escape(spelling)}</tt:TZ></tds:TimeZone>"
    if ntp:
        body = (
            "<tds:SetSystemDateAndTime><tds:DateTimeType>NTP</tds:DateTimeType>"
            f"<tds:DaylightSavings>false</tds:DaylightSavings>{zone}"
            "</tds:SetSystemDateAndTime>"
        )
    else:
        # Manual: the hub's own clock.
        now = datetime.now(UTC)
        body = (
            "<tds:SetSystemDateAndTime><tds:DateTimeType>Manual</tds:DateTimeType>"
            f"<tds:DaylightSavings>false</tds:DaylightSavings>{zone}"
            "<tds:UTCDateTime>"
            f"<tt:Date><tt:Year>{now.year}</tt:Year><tt:Month>{now.month}</tt:Month>"
            f"<tt:Day>{now.day}</tt:Day></tt:Date>"
            f"<tt:Time><tt:Hour>{now.hour}</tt:Hour>"
            f"<tt:Minute>{now.minute}</tt:Minute>"
            f"<tt:Second>{now.second}</tt:Second></tt:Time>"
            "</tds:UTCDateTime></tds:SetSystemDateAndTime>"
        )
    await client.call(client.device_url, f"{DEVICE_NS}/SetSystemDateAndTime", body)


async def _settled(
    client: OnvifClient,
    wanted: int,
    sleep: Callable[[float], Awaitable[Any]],
    settle: float,
) -> Reading | None:
    """The camera's clock after a write; None when it cannot be read.

    Read again once when its local time is not in ``wanted`` yet.
    """

    reading: Reading | None = None
    for attempt in range(2):
        if attempt:
            # Some cameras move their local time a moment after they answer.
            await sleep(settle)
        try:
            reading = await read_clock(client)
        except CameraError:
            return None
        if reading.offset is None or reading.offset == wanted:
            break
    return reading


async def shown_offset(
    client: OnvifClient,
    wanted: int,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    settle: float = 1.0,
) -> int | None:
    """The offset the camera's local time has after a write; None: unknown."""

    reading = await _settled(client, wanted, sleep, settle)
    return reading.offset if reading else None


async def write_clock(
    client: OnvifClient,
    *,
    ntp: bool,
    server: str = "",
    time_zone: str | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    settle: float = 1.0,
) -> dict:
    """Set the camera's clock and zone, and check its local time followed.

    ``ntp``: the camera keeps time from ``server``; otherwise it takes the
    hub's clock now. Either way it gets the hub's zone, spelled one way
    after another until the camera's own local time is in that zone.

    Returns ``wantedMinutes`` (the hub's zone, east of UTC), ``tried`` (each
    spelling with the offset the camera then showed) and ``applied``:

    - True: the camera's local time is in the hub's zone.
    - False: no spelling put it there. A camera whose local time never moved
      is left with the first spelling; one that moved to another zone is put
      back in the zone it had.
    - None: the camera reports no local time, so nothing could be checked
      and one spelling was written, as before 0.1.72.
    """

    wanted = offset_minutes(time_zone)
    short = _abbreviation(time_zone)
    before: Reading | None = None
    with contextlib.suppress(CameraError):
        before = await read_clock(client)
    had = before.offset if before else None
    queue = tz_spellings(wanted, before.time_zone if before else "", had, short)
    if ntp:
        await client.call(
            client.device_url,
            f"{DEVICE_NS}/SetNTP",
            "<tds:SetNTP><tds:FromDHCP>false</tds:FromDHCP><tds:NTPManual>"
            f"<tt:Type>DNS</tt:Type><tt:DNSname>{escape(server)}</tt:DNSname>"
            "</tds:NTPManual></tds:SetNTP>",
        )
    tried: list[dict] = []
    written: list[str] = []
    applied: bool | None = None
    refused: CameraError | None = None
    moved = False
    started = _monotonic()
    while queue and len(tried) < MAX_SPELLINGS:
        if written and _monotonic() - started > BUDGET_SECONDS:
            break
        spelling = queue.pop(0)
        try:
            await _write(client, ntp, spelling)
        except CameraError as err:
            if err.code != "camera_onvif_failed":
                raise
            # A fault may be about this spelling alone: the next may pass.
            refused = refused or err
            tried.append({"tz": spelling, "refused": True})
            continue
        written.append(spelling)
        after = await _settled(client, wanted, sleep, settle)
        shown = after.offset if after else None
        tried.append({"tz": spelling, "offsetMinutes": shown})
        if after is None or shown is None:
            applied = None
            break
        applied = shown == wanted
        if applied:
            break
        if had is not None and shown != had:
            # It read the spelling, as another zone: the way it now writes
            # that zone tells how it reads one.
            moved = True
            done = {entry["tz"] for entry in tried}
            queue = [
                text
                for text in tz_spellings(wanted, after.time_zone, shown, short)
                if text not in done
            ]
        had = shown
    if not written:
        raise refused or CameraError(
            "camera_onvif_failed", "攝影機的 ONVIF 服務拒絕了請求"
        )
    if applied is False:
        # One that never moved keeps the spelling every earlier version wrote.
        back = before.time_zone if moved and before and before.time_zone else written[0]
        if back != written[-1]:
            with contextlib.suppress(CameraError):
                await _write(client, ntp, back)
    return {"wantedMinutes": wanted, "applied": applied, "tried": tried}

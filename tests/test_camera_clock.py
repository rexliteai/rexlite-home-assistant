"""Time zone spellings and the camera's clock reading."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

PACKAGE = Path(__file__).parents[1] / "custom_components/rexlite"
package = types.ModuleType("rexlite_camera_clock_tests")
package.__path__ = [str(PACKAGE)]
sys.modules[package.__name__] = package
for name in ("camera_probe", "camera_clock"):
    spec = importlib.util.spec_from_file_location(
        f"{package.__name__}.{name}", PACKAGE / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
m = sys.modules[f"{package.__name__}.camera_clock"]

WINTER = datetime(2026, 1, 15, tzinfo=UTC)
SUMMER = datetime(2026, 7, 15, tzinfo=UTC)


def reading(inner: str):
    """What ``read_clock`` makes of a SystemDateAndTime."""

    root = ET.fromstring(f"<SystemDateAndTime>{inner}</SystemDateAndTime>")
    return m.Reading(
        ntp=False,
        time_zone="",
        utc=m._moment(root.find("UTCDateTime")),
        local=m._moment(root.find("LocalDateTime")),
    )


def moment(tag: str, *values: int) -> str:
    year, month, day, hour, minute, second = values
    return (
        f"<{tag}><Time><Hour>{hour}</Hour><Minute>{minute}</Minute>"
        f"<Second>{second}</Second></Time><Date><Year>{year}</Year>"
        f"<Month>{month}</Month><Day>{day}</Day></Date></{tag}>"
    )


class ZoneTests(unittest.TestCase):
    def test_offset_of_a_zone_now(self):
        self.assertEqual(m.offset_minutes("Asia/Taipei", WINTER), 480)
        self.assertEqual(m.offset_minutes("Asia/Kolkata", WINTER), 330)
        self.assertEqual(m.offset_minutes("America/New_York", WINTER), -300)
        self.assertEqual(m.offset_minutes("America/New_York", SUMMER), -240)
        self.assertEqual(m.offset_minutes("Etc/UTC", WINTER), 0)
        # An unknown or missing zone is Taiwan's, where the hubs are.
        self.assertEqual(m.offset_minutes("Nowhere/City", WINTER), 480)
        self.assertEqual(m.offset_minutes(None, WINTER), 480)

    def test_posix_time_zone(self):
        self.assertEqual(m.posix_tz("Asia/Taipei", WINTER), "UTC-8")
        self.assertEqual(m.posix_tz("Asia/Kolkata", WINTER), "UTC-5:30")
        self.assertEqual(m.posix_tz("America/New_York", WINTER), "UTC+5")
        self.assertEqual(m.posix_tz("Nowhere/City", WINTER), "UTC-8")

    def test_abbreviation_only_when_the_zone_has_a_name(self):
        self.assertEqual(m._abbreviation("Asia/Taipei", WINTER), "CST")
        self.assertEqual(m._abbreviation("America/New_York", SUMMER), "EDT")
        # "+04" is a number, not a name a POSIX TZ could start with.
        self.assertEqual(m._abbreviation("Asia/Dubai", WINTER), "")


class SpellingTests(unittest.TestCase):
    def test_a_cameras_own_spelling_at_another_offset(self):
        cases = {
            "GMT+0GMT": "GMT-8GMT",  # TP-Link InSight
            "GMT-8GMT": "GMT-8GMT",
            "GMT0": "GMT-8",
            "UTC-8": "UTC-8",
            "CST-8:00:00": "CST-8:00:00",  # Hikvision
            "GMT+00:00": "GMT-08:00",
            "TaipeiStandardTime-8": "TaipeiStandardTime-8",
            "<+00>0": "<+00>-8",
            # A daylight saving rule goes with the zone the camera had.
            "CET-1CEST,M3.5.0,M10.5.0/3": "CET-8",
        }
        for reported, expected in cases.items():
            self.assertEqual(m.mirrored(reported, 480), expected, reported)
        self.assertEqual(m.mirrored("GMT+0GMT", 330), "GMT-5:30GMT")
        self.assertEqual(m.mirrored("GMT+0GMT", -300), "GMT+5GMT")
        self.assertEqual(m.mirrored("GMT-08:00", 480, posix=False), "GMT+08:00")

    def test_what_cannot_be_respelled(self):
        for reported in ("", "UTC", "Asia/Taipei", "8", "+08:00"):
            self.assertIsNone(m.mirrored(reported, 480), reported)
        self.assertIsNone(m.mirrored("A" * 60 + "0", 480))

    def test_how_a_camera_writes_its_zone(self):
        self.assertIs(m._reads_posix("GMT-8GMT", 480), True)
        self.assertIs(m._reads_posix("CST-8", 480), True)
        self.assertIs(m._reads_posix("EST5EDT", -300), True)
        self.assertIs(m._reads_posix("GMT+08:00", 480), False)
        self.assertIs(m._reads_posix("UTC-05:00", -300), False)
        # Nothing to tell from: no local time, a zero offset, or a zone that
        # does not match the local time either way.
        self.assertIsNone(m._reads_posix("GMT-8GMT", None))
        self.assertIsNone(m._reads_posix("GMT+0GMT", 0))
        self.assertIsNone(m._reads_posix("UTC-8", 0))
        self.assertIsNone(m._reads_posix("UTC-8", 540))
        self.assertIsNone(m._reads_posix("Asia/Taipei", 480))

    def test_spellings_start_with_the_one_always_written(self):
        self.assertEqual(
            m.tz_spellings(480, abbreviation="CST"),
            ["UTC-8", "CST-8", "GMT-8", "GMT-08:00", "UTC+08:00", "GMT+08:00"],
        )
        # A camera that prints UTC: its own spelling right after.
        self.assertEqual(
            m.tz_spellings(480, "GMT+0GMT", 0, "CST"),
            ["UTC-8", "GMT-8GMT", "CST-8", "GMT-8", "GMT-08:00", "GMT+8GMT"],
        )
        self.assertEqual(
            m.tz_spellings(330, "", None, "IST"),
            ["UTC-5:30", "IST-5:30", "GMT-5:30", "GMT-05:30", "UTC+05:30", "GMT+05:30"],
        )

    def test_spellings_keep_to_the_sign_the_camera_shows(self):
        # GMT-9GMT beside a local time nine hours ahead: POSIX, like the hub.
        self.assertEqual(
            m.tz_spellings(480, "GMT-9GMT", 540, "CST"),
            ["GMT-8GMT", "UTC-8", "CST-8", "GMT-8", "GMT-08:00"],
        )
        # GMT+09:00 beside the same local time: the everyday sign. A POSIX
        # spelling would put this camera in UTC-8.
        self.assertEqual(
            m.tz_spellings(480, "GMT+09:00", 540, "CST"),
            ["GMT+08:00", "UTC+08:00", "UTC+8", "GMT+8"],
        )
        # Already right: the first write is the zone the camera has.
        self.assertEqual(m.tz_spellings(480, "GMT-8GMT", 480, "CST")[0], "GMT-8GMT")
        # In the mirrored zone after a POSIX spelling: the everyday sign.
        self.assertEqual(m.tz_spellings(480, "UTC-08:00", -480, "CST")[0], "UTC+08:00")
        for reported, shown in (("GMT-9GMT", 540), ("GMT+09:00", 540), ("", None)):
            every = m.tz_spellings(480, reported, shown, "CST")
            self.assertEqual(len(every), len(set(every)))
            self.assertLessEqual(len(every), m.MAX_SPELLINGS)


class ReadingTests(unittest.TestCase):
    def test_offset_is_the_local_time_past_the_utc_clock(self):
        utc = moment("UTCDateTime", 2026, 12, 7, 2, 49, 35)
        # InSight S385, 南港展覽館: the picture printed 02:49:35.
        self.assertEqual(
            reading(utc + moment("LocalDateTime", 2026, 12, 7, 2, 49, 35)).offset, 0
        )
        self.assertEqual(
            reading(utc + moment("LocalDateTime", 2026, 12, 7, 10, 49, 35)).offset, 480
        )
        self.assertEqual(
            reading(utc + moment("LocalDateTime", 2026, 12, 6, 21, 49, 35)).offset, -300
        )
        self.assertEqual(
            reading(utc + moment("LocalDateTime", 2026, 12, 7, 8, 19, 35)).offset, 330
        )
        # The two were taken a second apart.
        self.assertEqual(
            reading(utc + moment("LocalDateTime", 2026, 12, 7, 10, 49, 36)).offset, 480
        )

    def test_no_offset_without_a_usable_local_time(self):
        utc = moment("UTCDateTime", 2026, 12, 7, 2, 49, 35)
        self.assertIsNone(reading(utc).offset)
        self.assertIsNone(
            reading(moment("LocalDateTime", 2026, 12, 7, 2, 49, 35)).offset
        )
        # Not a time zone: a local clock that was never set.
        self.assertIsNone(
            reading(utc + moment("LocalDateTime", 1970, 1, 1, 0, 0, 0)).offset
        )
        self.assertIsNone(
            reading(utc + moment("LocalDateTime", 2026, 12, 8, 2, 49, 35)).offset
        )
        self.assertIsNone(
            reading(utc + moment("LocalDateTime", 2026, 13, 7, 2, 0, 0)).local
        )
        self.assertIsNone(
            reading(
                utc + "<LocalDateTime><Time><Hour>2</Hour></Time></LocalDateTime>"
            ).local
        )


if __name__ == "__main__":
    unittest.main()

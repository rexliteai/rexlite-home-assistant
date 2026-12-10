"""攝影機設定 in backups: copied before a backup, written back after a restore."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

sys.path.insert(0, str(Path(__file__).parent))
import test_frigate_bridge as base  # noqa: E402 - shares the scripted Frigate

m = base.m
spec = importlib.util.spec_from_file_location(
    f"{base.package.__name__}.camera_backup", base.PACKAGE / "camera_backup.py"
)
cb = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cb
spec.loader.exec_module(cb)

CAMERA = "m6d459e1198784b8fa0eec25491d50018"
PLACEHOLDER = {"name_of_your_camera": base.EXISTING["name_of_your_camera"]}
# Frigate's file names the camera passwords; only /api/config hides them.
STREAMS = {
    CAMERA: ["rtsp://admin:s3cret%21Pass@192.168.2.170:554/stream1#backchannel=0"],
    f"{CAMERA}_sub": [
        "rtsp://admin:s3cret%21Pass@192.168.2.170:554/stream2#backchannel=0"
    ],
}
GROUPS = {"大門": {"cameras": [CAMERA], "icon": "LuDoorOpen", "order": 1}}
GARAGE = {
    "friendly_name": "車庫",
    "enabled": True,
    "ffmpeg": {
        "inputs": [{"path": "rtsp://127.0.0.1:8554/garage", "roles": ["record"]}]
    },
    "detect": {"enabled": False},
    "record": {"enabled": True, "continuous": {"days": 3}},
}


class RawFrigate(base.Frigate):
    """The scripted Frigate with its file as written and ``config/save``.

    ``continuous`` is the recording vocabulary this Frigate takes (0.16 and
    later); ``refuse`` are camera keys it does not know. A refused file is not
    written, as Frigate checks it first.
    """

    def __init__(
        self,
        *,
        cameras: dict | None = None,
        streams: dict | None = None,
        groups: dict | None = None,
        continuous: bool = True,
        refuse: tuple[str, ...] = (),
        **kwargs,
    ):
        super().__init__(**kwargs)
        cameras = copy.deepcopy(base.EXISTING if cameras is None else cameras)
        streams = copy.deepcopy(STREAMS if streams is None else streams)
        self.config = {
            "version": "0.17-0" if continuous else "0.15-1",
            "mqtt": {"enabled": False},
            "detectors": {"cpu1": {"type": "cpu"}},
            "cameras": cameras,
            "go2rtc": {"streams": streams, "webrtc": {"candidates": ["stun:8555"]}},
        }
        if groups:
            self.config["camera_groups"] = copy.deepcopy(groups)
        self.continuous = continuous
        self.refuse = set(refuse)
        self.saves: list[dict] = []
        self.go2rtc = {name: {"producers": []} for name in streams}
        self.running = {name: 5.0 for name in cameras}

    def request(self, method: str, url, **kwargs):
        parts = urlsplit(str(url))
        mine = {
            ("GET", "/api/config/raw"),
            ("POST", "/api/config/save"),
            ("GET", "/api/config"),
        }
        if (
            parts.port == 5050
            and (method, parts.path) in mine
            and not (self.down or self.restarting)
        ):
            self.calls.append((method, str(url), kwargs))
            if parts.path == "/api/config/raw":
                text = yaml.safe_dump(self.config, sort_keys=False, allow_unicode=True)
                return base.Response(200, json.dumps(text))
            if parts.path == "/api/config/save":
                return self.save(parse_qs(parts.query), kwargs)
            record = (
                {"continuous": {"days": 0}, "motion": {"days": 0}}
                if self.continuous
                else {"retain": {"days": 0, "mode": "all"}}
            )
            return base.Response(
                200, {**self.config, "record": {"enabled": False, **record}}
            )
        return super().request(method, url, **kwargs)

    def save(self, query: dict, kwargs: dict):
        assert query == {"save_option": ["saveonly"]}, query
        assert kwargs["headers"]["Content-Type"] == "text/plain"
        config = yaml.safe_load(kwargs["data"].decode())
        self.saves.append(config)
        if self.reject or self.problems(config):
            return base.Response(
                400, {"success": False, "message": "Your configuration is invalid."}
            )
        self.config = config
        return base.Response(200, {"success": True, "message": "Config saved."})

    def problems(self, config: dict) -> list[str]:
        found = []
        for name, camera in (config.get("cameras") or {}).items():
            record = camera.get("record") or {}
            if self.continuous and "retain" in record:
                found.append(f"{name}.record.retain")
            if not self.continuous and {"continuous", "motion"} & set(record):
                found.append(f"{name}.record.continuous")
            found += [f"{name}.{key}" for key in self.refuse & set(camera)]
        return found


class Store(base.Store):
    def __init__(self, data=None, broken: bool = False):
        super().__init__(data)
        self.broken = broken
        self.removed = 0

    async def async_save(self, data):
        if self.broken:
            raise OSError("disk full")
        await super().async_save(data)

    async def async_remove(self):
        if self.broken:
            raise OSError("read-only")
        self.data = None
        self.removed += 1


def new_hub(**kwargs) -> RawFrigate:
    """A hub just installed: Frigate's sample camera only."""

    return RawFrigate(cameras=PLACEHOLDER, streams={}, **kwargs)


def saved_from(frigate: RawFrigate) -> dict:
    return asyncio.run(base.bridge(frigate).camera_backup())


async def restore(bridge, saved: dict) -> dict:
    await bridge.start_restore(saved, base.OPERATION)
    await bridge.active
    return bridge.job(base.OPERATION)


class SectionTests(unittest.TestCase):
    def test_backup_keeps_cameras_streams_and_groups_not_the_sample(self):
        saved = saved_from(RawFrigate(groups=GROUPS))

        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["frigate"], "0.17.1-416a9b7")
        self.assertEqual(list(saved["cameras"]), [CAMERA])
        self.assertEqual(saved["cameras"][CAMERA], base.EXISTING[CAMERA])
        # With the passwords: a restored camera needs them.
        self.assertEqual(saved["streams"], STREAMS)
        self.assertEqual(saved["groups"], GROUPS)

    def test_a_frigate_without_cameras_has_nothing_to_keep(self):
        self.assertIsNone(saved_from(new_hub()))

    def test_retention_follows_the_frigate_it_goes_into(self):
        old = {"record": {"enabled": True, "retain": {"days": 7, "mode": "all"}}}
        motion = {"record": {"retain": {"days": 2, "mode": "motion"}}}
        new = {"record": {"enabled": True, "continuous": {"days": 5}}}

        self.assertEqual(
            m.adapt_camera(old, continuous=True)["record"],
            {"enabled": True, "continuous": {"days": 7}},
        )
        self.assertEqual(
            m.adapt_camera(motion, continuous=True)["record"], {"motion": {"days": 2}}
        )
        self.assertEqual(
            m.adapt_camera(new, continuous=False)["record"],
            {"enabled": True, "retain": {"days": 5, "mode": "all"}},
        )
        self.assertEqual(m.adapt_camera(new, continuous=True), new)
        self.assertEqual(
            m.adapt_camera({"live": {"stream_name": "main"}}, continuous=True),
            {"live": {"streams": {"main": "main"}}},
        )
        # The backup itself is left as it was.
        self.assertIn("retain", old["record"])

    def test_trimmed_camera_keeps_what_the_hub_writes(self):
        camera = {
            **base.EXISTING[CAMERA],
            "zones": {"門口": {"coordinates": "0,0,1,1"}},
            "audio_transcription": {"enabled": True},
            "ffmpeg": {
                "inputs": [
                    {
                        "path": "rtsp://127.0.0.1:8554/x",
                        "roles": ["record"],
                        "global_args": "-hide_banner",
                    }
                ],
                "hwaccel_args": [],
                "output_args": {"record": "preset-record-generic"},
            },
            "objects": {"track": ["person"], "genai": {"enabled": True}},
        }

        trimmed = m.trim_camera(camera)

        self.assertEqual(
            set(trimmed),
            {"friendly_name", "enabled", "ffmpeg", "detect", "record", "onvif"}
            | {"live", "objects"},
        )
        self.assertEqual(
            trimmed["ffmpeg"],
            {
                "inputs": [{"path": "rtsp://127.0.0.1:8554/x", "roles": ["record"]}],
                "hwaccel_args": [],
            },
        )
        self.assertEqual(trimmed["objects"], {"track": ["person"]})


class RestoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_hub_gets_the_cameras_and_drops_the_sample(self):
        saved = await base.bridge(RawFrigate(groups=GROUPS)).camera_backup()
        frigate = new_hub()

        job = await restore(base.bridge(frigate), saved)

        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(job["kind"], "restore")
        self.assertEqual(job["label"], "1 台攝影機")
        self.assertEqual(
            job["result"],
            {
                "cameras": 1,
                "added": 1,
                "removed": 0,
                "changed": 0,
                "restarted": True,
                "trimmed": False,
                "alarms": None,
            },
        )
        # Frigate's sample camera goes along.
        self.assertEqual(frigate.config["cameras"], saved["cameras"])
        self.assertEqual(frigate.config["go2rtc"]["streams"], STREAMS)
        self.assertEqual(frigate.config["camera_groups"], GROUPS)
        # Everything else stays this hub's own.
        self.assertEqual(frigate.config["version"], "0.17-0")
        self.assertEqual(frigate.config["detectors"], {"cpu1": {"type": "cpu"}})
        self.assertEqual(
            frigate.config["go2rtc"]["webrtc"], {"candidates": ["stun:8555"]}
        )
        # Live restreams before Frigate checks the file; one restart.
        self.assertEqual(
            {name: info.get("src") for name, info in frigate.go2rtc.items()},
            {name: sources[0] for name, sources in STREAMS.items()},
        )
        self.assertEqual(frigate.restarts, 1)
        self.assertEqual(len(frigate.saves), 1)
        # Frigate's sample camera never recorded: nothing to switch off.
        self.assertEqual(frigate.config_sets, [])

    async def test_same_settings_change_nothing(self):
        frigate = RawFrigate(groups=GROUPS)
        saved = await base.bridge(frigate).camera_backup()

        job = await restore(base.bridge(frigate), saved)

        self.assertEqual(job["state"], "completed", job)
        self.assertFalse(job["result"]["restarted"])
        self.assertEqual((frigate.saves, frigate.restarts), ([], 0))

    async def test_a_camera_the_backup_lacks_is_switched_off_then_removed(self):
        saved = await base.bridge(RawFrigate()).camera_backup()
        frigate = RawFrigate(
            cameras={**base.EXISTING, "garage": GARAGE},
            streams={**STREAMS, "garage": ["rtsp://192.168.2.9:554/s1"]},
        )
        store = Store({"managed": {"garage": {"host": "192.168.2.9"}}})
        bridge = base.bridge(frigate, store)

        job = await restore(bridge, saved)

        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(job["result"]["removed"], 1)
        staged, final = frigate.saves
        self.assertIs(staged["cameras"]["garage"]["enabled"], False)
        self.assertIs(staged["cameras"]["garage"]["record"]["enabled"], False)
        self.assertNotIn("garage", final["cameras"])
        self.assertEqual(
            [body.get("update_topic") for body in frigate.config_sets],
            ["config/cameras/garage/record", "config/cameras/garage/enabled"],
        )
        self.assertEqual(list(frigate.config["cameras"]), [CAMERA])
        self.assertNotIn("garage", frigate.go2rtc)
        self.assertNotIn("garage", bridge.data["managed"])

    async def test_retention_is_written_as_this_frigate_reads_it(self):
        camera = copy.deepcopy(base.EXISTING[CAMERA])
        camera["record"] = {"enabled": True, "retain": {"days": 7, "mode": "all"}}
        saved = {"version": 1, "cameras": {CAMERA: camera}, "streams": STREAMS}
        frigate = new_hub()

        job = await restore(base.bridge(frigate), saved)

        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(
            frigate.config["cameras"][CAMERA]["record"],
            {"enabled": True, "continuous": {"days": 7}},
        )

        legacy = new_hub(continuous=False)
        camera["record"] = {"enabled": True, "continuous": {"days": 3}}
        job = await restore(base.bridge(legacy), saved)

        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(
            legacy.config["cameras"][CAMERA]["record"],
            {"enabled": True, "retain": {"days": 3, "mode": "all"}},
        )

    async def test_a_refused_camera_comes_back_with_what_the_hub_writes(self):
        camera = {**base.EXISTING[CAMERA], "audio_transcription": {"enabled": True}}
        saved = {
            "version": 1,
            "cameras": {CAMERA: camera},
            "streams": STREAMS,
            "groups": GROUPS,
        }
        frigate = new_hub(refuse=("audio_transcription",))

        job = await restore(base.bridge(frigate), saved)

        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(job["result"]["trimmed"])
        self.assertEqual(len(frigate.saves), 2)
        self.assertEqual(frigate.config["cameras"], {CAMERA: base.EXISTING[CAMERA]})
        self.assertNotIn("camera_groups", frigate.config)

    async def test_a_refused_backup_changes_nothing(self):
        saved = await base.bridge(RawFrigate()).camera_backup()
        frigate = RawFrigate(cameras={"garage": GARAGE}, streams={}, reject=True)
        before = copy.deepcopy(frigate.config)

        job = await restore(base.bridge(frigate), saved)

        self.assertEqual(job["state"], "failed", job)
        self.assertEqual(
            job["error"],
            {
                "code": "frigate_config_rejected",
                "message": "Frigate 未接受備份裡的攝影機設定，原設定已保留",
            },
        )
        self.assertEqual(frigate.config, before)
        # Checked before anything was switched off or restarted; the live
        # restreams made for the check are gone again.
        self.assertEqual((frigate.config_sets, frigate.restarts), ([], 0))
        self.assertEqual(frigate.go2rtc, {})

    async def test_plate_cameras_are_pointed_at_this_hub(self):
        saved = await base.bridge(RawFrigate()).camera_backup()
        bridge = base.bridge(new_hub())
        await bridge.plates.set_camera(CAMERA, setupAt="2026-12-01T00:00:00+00:00")
        pointed = []

        class Web:
            async def point_alarm_server(self, host, port, path):
                pointed.append((host, port, path))
                return "added"

        async def web(camera):
            return {"host": "192.168.2.170"}, Web()

        async def alarm_server(camera, host):
            return {"host": "192.168.2.5", "port": 8123, "path": "/api/webhook/w1"}

        bridge._web, bridge._alarm_server = web, alarm_server

        job = await restore(bridge, saved)

        self.assertEqual(pointed, [("192.168.2.5", 8123, "/api/webhook/w1")])
        self.assertEqual(
            job["result"]["alarms"], {"kept": 0, "updated": 0, "added": 1, "failed": 0}
        )


def keeper(bridge, export: Store | None = None, state: Store | None = None, **kw):
    async def sleep(_seconds):
        await asyncio.sleep(0)

    return cb.CameraBackup(
        bridge=bridge,
        export_store=export if export is not None else Store(),
        state_store=state if state is not None else Store(),
        create_task=lambda coro, name: asyncio.get_running_loop().create_task(coro),
        sleep=kw.pop("sleep", sleep),
        **kw,
    )


class KeeperTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_copy_is_made_for_a_backup_and_removed_after(self):
        export = Store()
        k = keeper(base.bridge(RawFrigate()), export)

        await k.export()

        self.assertEqual(list(export.data["cameras"]), [CAMERA])
        self.assertTrue(export.data["savedAt"])
        self.assertEqual((await k.snapshot())["cameras"]["lastExport"]["cameras"], 1)
        await k.discard()
        self.assertIsNone(export.data)

    async def test_frigate_down_leaves_the_cameras_out_and_says_so(self):
        frigate = RawFrigate()
        export, state = Store(), Store()
        k = keeper(base.bridge(frigate), export, state)
        await k.export()
        await k.discard()
        frigate.down = True

        await k.export()

        self.assertIsNone(export.data)
        last = (await k.snapshot())["cameras"]["lastExport"]
        self.assertFalse(last["ok"])
        self.assertEqual(last["cameras"], 0)
        self.assertEqual(last["error"]["code"], "frigate_unreachable")
        # After HA restarts (or on a restored hub) the record still knows Frigate.
        again = keeper(base.bridge(RawFrigate(down=True)), Store(), state)
        await again.export()
        self.assertFalse((await again.snapshot())["cameras"]["lastExport"]["ok"])

    async def test_a_hub_that_never_had_frigate_has_nothing_to_keep(self):
        export = Store({"version": 1, "cameras": {"stale": {}}})
        k = keeper(base.bridge(RawFrigate(down=True)), export)

        await k.export()

        self.assertIsNone(export.data)
        last = (await k.snapshot())["cameras"]["lastExport"]
        self.assertTrue(last["ok"])
        self.assertEqual(last["cameras"], 0)
        self.assertIsNone(last["error"])

    async def test_a_backup_never_fails_for_cameras(self):
        class Broken:
            async def camera_backup(self):
                raise RuntimeError("boom")

        k = keeper(Broken(), Store(broken=True), Store(broken=True))
        await k.export()  # nothing raised
        await keeper(Broken(), Store(broken=True)).discard()

    async def test_a_restored_copy_is_written_back_once_ha_has_started(self):
        saved = await base.bridge(RawFrigate(groups=GROUPS)).camera_backup()
        export = Store({**saved, "savedAt": "2026-12-10T01:00:00+00:00"})
        frigate = new_hub()
        k = keeper(base.bridge(frigate), export)

        await k.resume()
        await k.task

        self.assertEqual(export.data, None)
        self.assertEqual(frigate.config["cameras"], saved["cameras"])
        restored = (await k.snapshot())["cameras"]["restore"]
        self.assertEqual(restored["state"], "done")
        self.assertEqual(restored["savedAt"], "2026-12-10T01:00:00+00:00")
        self.assertEqual(restored["result"]["added"], 1)
        self.assertIsNone(k.state["pending"])

    async def test_the_copy_waits_for_frigate(self):
        saved = await base.bridge(RawFrigate()).camera_backup()
        frigate = new_hub(down=True)
        states = []

        async def sleep(_seconds):
            states.append(k.state["restore"]["state"])
            frigate.down = False
            await asyncio.sleep(0)

        k = keeper(base.bridge(frigate), Store(saved), sleep=sleep)
        await k.resume()
        await k.task

        self.assertEqual(states[0], "waiting")
        self.assertEqual(k.state["restore"]["state"], "done")
        self.assertEqual(k.state["restore"]["attempts"], 0)
        self.assertEqual(list(frigate.config["cameras"]), [CAMERA])

    async def test_three_refusals_give_the_copy_up(self):
        saved = await base.bridge(RawFrigate()).camera_backup()
        frigate = new_hub(reject=True)
        k = keeper(base.bridge(frigate), Store(saved))

        await k.resume()
        await k.task

        restored = k.state["restore"]
        self.assertEqual((restored["state"], restored["attempts"]), ("failed", 3))
        self.assertEqual(restored["error"]["code"], "frigate_config_rejected")
        self.assertIsNone(k.state["pending"])
        self.assertEqual(list(frigate.config["cameras"]), list(PLACEHOLDER))
        self.assertEqual(frigate.restarts, 0)

    async def test_a_copy_not_written_back_yet_goes_into_the_next_backup(self):
        saved = {"version": 1, "cameras": {CAMERA: {}}, "savedAt": "2026-12-09"}
        export = Store()
        k = keeper(base.bridge(new_hub()), export, Store({"pending": saved}))

        await k.export()

        self.assertEqual(export.data, saved)

    async def test_an_interrupted_restore_runs_again(self):
        saved = await base.bridge(RawFrigate()).camera_backup()
        state = Store(
            {"pending": saved, "restore": {"state": "running", "attempts": 1}}
        )
        frigate = new_hub()
        k = keeper(base.bridge(frigate), Store(), state)

        await k.resume()
        await k.task

        self.assertEqual(k.state["restore"]["state"], "done")
        self.assertEqual(list(frigate.config["cameras"]), [CAMERA])

    async def test_a_newer_format_is_not_written(self):
        export = Store({"version": 2, "cameras": {CAMERA: {}}})
        frigate = new_hub()
        k = keeper(base.bridge(frigate), export)

        await k.resume()
        await k.task

        restored = k.state["restore"]
        self.assertEqual(restored["state"], "failed")
        self.assertEqual(restored["error"]["code"], "camera_backup_unsupported")
        self.assertEqual(frigate.saves, [])

    async def test_nothing_to_resume_starts_nothing(self):
        k = keeper(base.bridge(new_hub()))

        await k.resume()

        self.assertIsNone(k.task)
        self.assertEqual(
            await k.snapshot(),
            {"version": 1, "cameras": {"lastExport": None, "restore": None}},
        )


if __name__ == "__main__":
    unittest.main()

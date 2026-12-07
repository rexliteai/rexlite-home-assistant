"""Camera-side ONVIF control against a scripted camera and Frigate."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import importlib.util
import json
import re
import sys
import types
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import unescape

import yaml

PACKAGE = Path(__file__).parents[1] / "custom_components/rexlite"
package = types.ModuleType("rexlite_camera_control_tests")
package.__path__ = [str(PACKAGE)]
sys.modules[package.__name__] = package
for name in ("camera_probe", "vigi_setup", "camera_control", "frigate_bridge"):
    spec = importlib.util.spec_from_file_location(
        f"{package.__name__}.{name}", PACKAGE / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
control_module = sys.modules[f"{package.__name__}.camera_control"]
bridge_module = sys.modules[f"{package.__name__}.frigate_bridge"]
clock_module = sys.modules[f"{package.__name__}.camera_clock"]
CameraError = sys.modules[f"{package.__name__}.camera_probe"].CameraError

CAMERA = "m6d459e1198784b8fa0eec25491d50018"
PASSWORD = "s3cret!Pass#1"
RAW = f"""
go2rtc:
  streams:
    {CAMERA}:
      - rtsp://admin:s3cret%21Pass%231@192.168.2.170:554/stream1#backchannel=0
    {CAMERA}_sub:
      - rtsp://admin:s3cret%21Pass%231@192.168.2.170:554/stream2#backchannel=0
cameras:
  {CAMERA}:
    friendly_name: VIGI C540V
    ffmpeg:
      inputs:
        - path: rtsp://127.0.0.1:8554/{CAMERA}
          roles: [record]
        - path: rtsp://127.0.0.1:8554/{CAMERA}_sub
          roles: [detect]
    onvif:
      host: 192.168.2.170
      port: 2020
      user: admin
      password: "{PASSWORD}"
"""

ENVELOPE = (
    '<?xml version="1.0"?><s:Envelope '
    'xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
    'xmlns:tt="http://www.onvif.org/ver10/schema" '
    'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
    'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
    'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" '
    'xmlns:timg="http://www.onvif.org/ver20/imaging/wsdl">'
    "<s:Body>{}</s:Body></s:Envelope>"
)
BASE = "http://192.168.2.170:2020"
# The same camera as the hub named its streams by height before 0.1.68, with
# Frigate's detect size taken from the sub stream.
NAMED = (
    RAW
    + f"""    detect:
      width: 640
      height: 360
    live:
      streams:
        1440P: {CAMERA}
        360P: {CAMERA}_sub
"""
)


def ptz_space(name: str, x=(-1, 1), y=(-1, 1)) -> str:
    """One entry of a node's SupportedPTZSpaces; zoom spaces have no YRange."""

    kind = "PanTilt" if "PanTilt" in name else "Zoom"
    ranges = f"<tt:XRange><tt:Min>{x[0]}</tt:Min><tt:Max>{x[1]}</tt:Max></tt:XRange>"
    if kind == "PanTilt":
        ranges += (
            f"<tt:YRange><tt:Min>{y[0]}</tt:Min><tt:Max>{y[1]}</tt:Max></tt:YRange>"
        )
    return (
        f"<tt:{name}><tt:URI>http://www.onvif.org/ver10/tptz/{kind}Spaces/"
        f"GenericSpace</tt:URI>{ranges}</tt:{name}>"
    )


def ptz_node(token: str, *spaces: str) -> str:
    return (
        f'<tptz:PTZNode token="{token}"><tt:Name>{token}</tt:Name>'
        f"<tt:SupportedPTZSpaces>{''.join(spaces)}</tt:SupportedPTZSpaces>"
        "<tt:MaximumNumberOfPresets>8</tt:MaximumNumberOfPresets>"
        "<tt:HomeSupported>false</tt:HomeSupported></tptz:PTZNode>"
    )


PAN_TILT = (
    ptz_space("AbsolutePanTiltPositionSpace"),
    ptz_space("RelativePanTiltTranslationSpace"),
    ptz_space("ContinuousPanTiltVelocitySpace"),
)
ZOOM = (
    ptz_space("AbsoluteZoomPositionSpace", x=(0, 1)),
    ptz_space("ContinuousZoomVelocitySpace"),
)
NODE = "PTZNODETOKEN"
# A camera that turns and zooms, and what a varifocal body may list all the same.
FULL_NODE = ptz_node(NODE, *PAN_TILT, *ZOOM)
ZOOM_NODE = ptz_node(NODE, *ZOOM)


def flatten(data: dict, prefix: str = ""):
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            yield from flatten(value, path)
        else:
            yield path, value


class Response:
    def __init__(self, status: int, payload=b"", headers=None):
        self.status = status
        self.payload = payload
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def read(self) -> bytes:
        if isinstance(self.payload, bytes):
            return self.payload
        return str(self.payload).encode()

    async def text(self) -> str:
        if isinstance(self.payload, bytes):
            return self.payload.decode()
        return (
            self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        )


def reads_posix(text: str) -> int | None:
    """Minutes east of UTC a POSIX TZ names: ``CST-8`` → 480."""

    found = re.fullmatch(
        r"(?:<[^>]+>|[A-Za-z]+)([+-]?)(\d{1,2})(?::(\d{2}))?(?::\d{2})?[^,]*", text
    )
    if not found:
        return None
    minutes = int(found.group(2)) * 60 + int(found.group(3) or 0)
    return minutes if found.group(1) == "-" else -minutes


def reads_gmt_only(text: str) -> int | None:
    """A camera that reads only the spelling it writes itself (``GMT-8GMT``)."""

    return reads_posix(text) if text.startswith("GMT") else None


def reads_everyday(text: str) -> int | None:
    """A camera that takes ``UTC+08:00`` as UTC+8 and nothing shorter."""

    found = re.fullmatch(r"(?:UTC|GMT)([+-])(\d{2}):(\d{2})", text)
    if not found:
        return None
    minutes = int(found.group(2)) * 60 + int(found.group(3))
    return minutes if found.group(1) == "+" else -minutes


def reads_nothing(_text: str) -> int | None:
    return None


def gmt_spelling(minutes: int) -> str:
    """TP-Link InSight's own spelling, as an LPR345Z reports UTC+8."""

    return f"GMT{'-' if minutes >= 0 else '+'}{abs(minutes) // 60}GMT"


class Site:
    """A VIGI-like ONVIF camera (port 2020) and the hub's Frigate (5050)."""

    def __init__(
        self,
        *,
        imaging: bool = True,
        password: str = PASSWORD,
        maker: str = "TP-Link",
        model: str = "VIGI C540V",
        nodes: str | None = FULL_NODE,
        node_token: str | None = NODE,
    ):
        self.imaging = imaging
        self.password = password
        self.maker = maker
        self.model = model
        # GetNodes' answer; None: the camera does not answer it.
        self.nodes = nodes
        # The node the profiles' PTZConfiguration names; None: no configuration.
        self.node_token = node_token
        self.raw = RAW
        self.actions: list[tuple[str, str]] = []
        self.presets = {"1": "大門", "2": "停車場"}
        self.image = {
            "Brightness": 50,
            "ColorSaturation": 50,
            "Contrast": 50,
            "Sharpness": 50,
            "IrCutFilter": "AUTO",
        }
        self.clock_mode = "Manual"
        # The camera's UTC clock; a manual SetSystemDateAndTime moves it.
        self.utc = datetime(2025, 9, 4, 1, 2, 3)
        # The zone it reports, and the one its picture really shows.
        self.tz = "UTC-8"
        self.zone = 480
        # LocalDateTime is optional in ONVIF: False leaves it out.
        self.local_time = True
        # Which TZ spellings the camera understands; others leave its zone.
        self.reads_tz = reads_posix
        # How it reports a zone it understood; None: as it was written.
        self.spells_tz = None
        # It keeps a spelling it could not read as its reported zone.
        self.keeps_unread_tz = False
        # It answers a spelling it cannot read with a fault.
        self.tz_fault = False
        # Reads that still show the old zone after a write.
        self.zone_lag = 0
        self.zone_next: int | None = None
        # The camera's own web page API on 443, as a TP-Link VIGI / InSight
        # has it; False: another maker's page, which answers HTML.
        self.page = False
        self.page_calls: list[dict] = []
        self.encoders = [
            {"w": 2560, "h": 1440, "fps": 15, "kbps": 2048},
            {"w": 640, "h": 360, "fps": 15, "kbps": 512},
        ]
        self.go2rtc: dict[str, str] = {}
        # Restreams go2rtc keeps connected for a call: it lists their medias.
        self.connected: set[str] = set()
        self.offers: list[tuple[str, str]] = []
        # go2rtc probes asked for: each would dial the camera. The hub asks none.
        self.probes: list[str] = []
        # The camera's RTSP offers an ONVIF audio backchannel (it takes sound).
        self.backchannel = True
        # False: go2rtc lists no medias, as when the call's camera is gone.
        self.listing = True
        self.ntp = ""
        # Frigate's config/set: (query keys and values in order, JSON body).
        self.config_sets: list[tuple[list[tuple[str, str]], dict]] = []
        self.reject_config = False
        self.restarts = 0

    def request(self, method: str, url, **kwargs):
        parts = urlsplit(str(url))
        if parts.scheme == "https":
            return self.web_page(parts.path, json.loads(kwargs["data"]))
        if parts.port == 5050:
            if parts.path == "/api/version":
                return Response(200, "0.17.1-416a9b7")
            if parts.path == "/api/config/raw":
                return Response(200, json.dumps(self.raw))
            if parts.path.endswith("/latest.jpg"):
                return Response(200, b"\xff\xd8jpeg\xff\xd9")
            if (method, parts.path) == ("PUT", "/api/config/set"):
                return self.config_set(parts.query, kwargs["json"])
            if (method, parts.path) == ("POST", "/api/restart"):
                self.restarts += 1
                return Response(200, {"success": True})
            if parts.path == "/api/stats":
                return Response(200, {"cameras": {CAMERA: {"camera_fps": 5.0}}})
            return Response(404, "")
        if parts.port == 1984:
            query = dict(
                pair.split("=", 1) for pair in parts.query.split("&") if "=" in pair
            )
            if method == "PUT":
                self.go2rtc[unquote(query["name"])] = unquote(query["src"])
                return Response(200, "")
            if method == "GET" and "src" not in query:
                return Response(
                    200, json.dumps({n: self.stream(n) for n in self.go2rtc})
                )
            if method == "GET":
                name = unquote(query["src"])
                if name not in self.go2rtc:
                    return Response(404, "")
                if {"video", "audio", "microphone"} & set(query):
                    # go2rtc's probe: it would connect the camera first.
                    self.probes.append(name)
                return Response(200, json.dumps(self.stream(name)))
            if method == "POST" and parts.path == "/api/webrtc":
                name = unquote(query["src"])
                self.offers.append((name, kwargs["json"]["sdp"]))
                self.connected.add(name)
                # As the real go2rtc: a browser microphone is answered sendrecv
                # whether or not the camera has a backchannel.
                answer = (
                    "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=sendonly\r\n"
                    "m=audio 9 UDP/TLS/RTP/SAVPF 0\r\na=sendrecv\r\n"
                )
                return Response(200, json.dumps({"type": "answer", "sdp": answer}))
            return Response(404, "")
        if parts.port != 2020:
            raise OSError("connection refused")
        body = kwargs["data"].decode()
        action = re.search(r'action="([^"]+)"', kwargs["headers"]["Content-Type"])
        name = action.group(1).rsplit("/", 1)[-1]
        self.actions.append((name, body))
        if name == "GetSystemDateAndTime":
            return self.system_date_and_time()
        if self.password not in (PASSWORD,) or "Username>admin<" not in body:
            return Response(400, ENVELOPE.format("<s:Fault>NotAuthorized</s:Fault>"))
        handler = getattr(self, f"on_{name}", None)
        if handler is None:
            return Response(
                400, ENVELOPE.format("<s:Fault>ActionNotSupported</s:Fault>")
            )
        return handler(body)

    def reply(self, inner: str):
        return Response(200, ENVELOPE.format(inner))

    def web_page(self, path: str, body: dict):
        """The page's JSON API: sign in, then ``set`` the zone the page's way."""

        if not self.page:
            return Response(200, "<html><body>IP Camera</body></html>")
        if path == "/":
            if "user_management" in body:
                offer = {
                    "code": -40407,
                    "encrypt_type": ["1"],
                    "key": "key",
                    "nonce": "nonce",
                    "passwdType": "md5",
                }
                return Response(200, json.dumps({"data": offer, "error_code": -40401}))
            secret = hashlib.md5(f"TPCQ75NF2Y:{self.password}".encode()).hexdigest()
            login = body["login"]
            if (login["username"], login["password"]) != ("admin", secret.upper()):
                refused = {"data": {"code": -40401, "time": 4}, "error_code": -40401}
                return Response(200, json.dumps(refused))
            return Response(200, json.dumps({"stok": "page-stok", "error_code": 0}))
        assert path == "/stok=page-stok/ds", path
        self.page_calls.append(body)
        written = unquote(body["system"]["basic"]["timezone"])
        sign, hours, minutes = re.fullmatch(r"UTC([+-])(\d\d):(\d\d)", written).groups()
        zone = (int(hours) * 60 + int(minutes)) * (1 if sign == "+" else -1)
        self.tz, self.zone_next = gmt_spelling(zone), zone
        return Response(200, json.dumps({"error_code": 0}))

    def system_date_and_time(self):
        if self.zone_next is not None:
            if self.zone_lag:
                self.zone_lag -= 1
            else:
                self.zone, self.zone_next = self.zone_next, None

        def moment(tag: str, at: datetime) -> str:
            return (
                f"<tt:{tag}><tt:Time><tt:Hour>{at.hour}</tt:Hour>"
                f"<tt:Minute>{at.minute}</tt:Minute>"
                f"<tt:Second>{at.second}</tt:Second></tt:Time>"
                f"<tt:Date><tt:Year>{at.year}</tt:Year><tt:Month>{at.month}</tt:Month>"
                f"<tt:Day>{at.day}</tt:Day></tt:Date></tt:{tag}>"
            )

        local = (
            moment("LocalDateTime", self.utc + timedelta(minutes=self.zone))
            if self.local_time
            else ""
        )
        return self.reply(
            "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime>"
            f"<tt:DateTimeType>{self.clock_mode}</tt:DateTimeType>"
            "<tt:DaylightSavings>false</tt:DaylightSavings>"
            f"<tt:TimeZone><tt:TZ>{self.tz}</tt:TZ></tt:TimeZone>"
            f"{moment('UTCDateTime', self.utc)}{local}"
            "</tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>"
        )

    def stream(self, name: str) -> dict:
        """go2rtc's JSON for a restream: medias only while a call keeps it open."""

        source = self.go2rtc[name]
        if not self.listing or name not in self.connected:
            return {"producers": [{"url": source}], "consumers": None}
        medias = ["video, recvonly, H264", "audio, recvonly, PCMA/8000"]
        # go2rtc asks for the backchannel unless the source turns it off.
        if self.backchannel and "#" not in source:
            medias.append("audio, sendonly, PCMA/8000")
        producer = {"id": 7, "format_name": "rtsp", "url": source, "medias": medias}
        return {"producers": [producer], "consumers": [{"format_name": "webrtc"}]}

    def config_set(self, query: str, body: dict):
        """Frigate's ``PUT /api/config/set`` on the YAML file, in its order.

        Query keys apply first and in order, values through
        ``ast.literal_eval`` unless they hold a comma; otherwise the body's
        ``config_data`` is flattened. "" deletes a key (a missing one is a 500).
        """

        pairs = [(k, v[0]) for k, v in parse_qs(query, keep_blank_values=True).items()]
        self.config_sets.append((pairs, body))
        if self.reject_config:
            return Response(400, {"success": False, "message": "Error parsing config."})
        updates = []
        for key, value in pairs:
            if "," not in value:
                with contextlib.suppress(ValueError, SyntaxError):
                    value = ast.literal_eval(value)
            updates.append((key, value))
        if not pairs:
            updates = list(flatten(body["config_data"]))
        config = yaml.safe_load(self.raw)
        for key, value in updates:
            *path, last = key.split(".")
            target = config
            for part in path:
                if not isinstance(target.get(part), dict):
                    target[part] = {}
                target = target[part]
            if value == "":
                if last not in target:
                    return Response(500, {"success": False})
                del target[last]
            else:
                target[last] = value
        self.raw = yaml.safe_dump(config, sort_keys=False, allow_unicode=True)
        return Response(
            200, {"success": True, "message": "Config successfully updated"}
        )

    def live_streams(self) -> dict:
        return (
            yaml.safe_load(self.raw)["cameras"][CAMERA].get("live", {}).get("streams")
        )

    def on_GetStreamUri(self, body):
        path = "stream1" if "profile_1" in body else "stream2"
        return self.reply(
            "<trt:GetStreamUriResponse><trt:MediaUri>"
            f"<tt:Uri>rtsp://192.168.0.60:554/{path}</tt:Uri>"
            "</trt:MediaUri></trt:GetStreamUriResponse>"
        )

    def on_GetCapabilities(self, _body):
        imaging = (
            f"<tt:Imaging><tt:XAddr>{BASE}/onvif/service</tt:XAddr></tt:Imaging>"
            if self.imaging
            else ""
        )
        return self.reply(
            "<tds:GetCapabilitiesResponse><tds:Capabilities>"
            f"{imaging}"
            # The camera reports its old DHCP address; the hub uses the real one.
            "<tt:Media><tt:XAddr>http://192.168.0.60:2020/onvif/service</tt:XAddr></tt:Media>"
            f"<tt:PTZ><tt:XAddr>{BASE}/onvif/service</tt:XAddr></tt:PTZ>"
            "</tds:Capabilities></tds:GetCapabilitiesResponse>"
        )

    def on_GetDeviceInformation(self, _body):
        return self.reply(
            "<tds:GetDeviceInformationResponse>"
            f"<tds:Manufacturer>{self.maker}</tds:Manufacturer>"
            f"<tds:Model>{self.model}</tds:Model>"
            "<tds:FirmwareVersion>2.0.1 Build 250101</tds:FirmwareVersion>"
            "<tds:SerialNumber>ABC123</tds:SerialNumber>"
            "<tds:HardwareId>1.0</tds:HardwareId>"
            "</tds:GetDeviceInformationResponse>"
        )

    def on_GetNodes(self, _body):
        if self.nodes is None:
            return Response(
                400, ENVELOPE.format("<s:Fault>ActionNotSupported</s:Fault>")
            )
        return self.reply(
            f"<tptz:GetNodesResponse>{self.nodes}</tptz:GetNodesResponse>"
        )

    def on_GetProfiles(self, _body):
        space = "http://www.onvif.org/ver10/tptz"
        ptz = (
            '<tt:PTZConfiguration token="ptz_cfg"><tt:Name>PTZ</tt:Name>'
            f"<tt:UseCount>2</tt:UseCount><tt:NodeToken>{self.node_token}</tt:NodeToken>"
            f"<tt:DefaultContinuousPanTiltVelocitySpace>{space}/PanTiltSpaces/"
            "VelocityGenericSpace</tt:DefaultContinuousPanTiltVelocitySpace>"
            f"<tt:DefaultContinuousZoomVelocitySpace>{space}/ZoomSpaces/"
            "VelocityGenericSpace</tt:DefaultContinuousZoomVelocitySpace>"
            "<tt:DefaultPTZTimeout>PT10S</tt:DefaultPTZTimeout></tt:PTZConfiguration>"
            if self.node_token
            else ""
        )
        profiles = "".join(
            f'<trt:Profiles token="profile_{i}"><tt:Name>{name}</tt:Name>'
            "<tt:VideoSourceConfiguration><tt:SourceToken>vsrc</tt:SourceToken>"
            "</tt:VideoSourceConfiguration>"
            f'<tt:VideoEncoderConfiguration token="enc_{i}">'
            "<tt:Name>enc</tt:Name><tt:UseCount>1</tt:UseCount>"
            f"<tt:Encoding>H264</tt:Encoding><tt:Resolution><tt:Width>{e['w']}</tt:Width>"
            f"<tt:Height>{e['h']}</tt:Height></tt:Resolution><tt:Quality>4</tt:Quality>"
            f"<tt:RateControl><tt:FrameRateLimit>{e['fps']}</tt:FrameRateLimit>"
            "<tt:EncodingInterval>1</tt:EncodingInterval>"
            f"<tt:BitrateLimit>{e['kbps']}</tt:BitrateLimit></tt:RateControl>"
            f"</tt:VideoEncoderConfiguration>{ptz}</trt:Profiles>"
            for i, (name, e) in enumerate(
                (("mainStream", self.encoders[0]), ("minorStream", self.encoders[1])), 1
            )
        )
        return self.reply(
            f"<trt:GetProfilesResponse>{profiles}</trt:GetProfilesResponse>"
        )

    def on_GetVideoEncoderConfigurationOptions(self, body):
        main = "enc_1" in body
        sizes = ((2560, 1440), (1920, 1080), (1280, 720)) if main else ((640, 360),)
        resolutions = "".join(
            f"<tt:ResolutionsAvailable><tt:Width>{w}</tt:Width><tt:Height>{h}</tt:Height>"
            "</tt:ResolutionsAvailable>"
            for w, h in sizes
        )
        return self.reply(
            "<trt:GetVideoEncoderConfigurationOptionsResponse><trt:Options>"
            f"<tt:H264>{resolutions}<tt:FrameRateRange><tt:Min>1</tt:Min>"
            "<tt:Max>25</tt:Max></tt:FrameRateRange></tt:H264>"
            "<tt:Extension><tt:H264><tt:BitrateRange><tt:Min>256</tt:Min>"
            "<tt:Max>4096</tt:Max></tt:BitrateRange></tt:H264></tt:Extension>"
            "</trt:Options></trt:GetVideoEncoderConfigurationOptionsResponse>"
        )

    def on_SetVideoEncoderConfiguration(self, body):
        index = 0 if 'token="enc_1"' in body else 1
        for key, tag in (
            ("w", "Width"),
            ("h", "Height"),
            ("fps", "FrameRateLimit"),
            ("kbps", "BitrateLimit"),
        ):
            found = re.search(rf":{tag}>(\d+)<", body)
            if found:
                self.encoders[index][key] = int(found.group(1))
        return self.reply("<trt:SetVideoEncoderConfigurationResponse/>")

    def on_GetPresets(self, _body):
        presets = "".join(
            f'<tptz:Preset token="{t}"><tt:Name>{n}</tt:Name></tptz:Preset>'
            for t, n in self.presets.items()
        )
        return self.reply(
            f"<tptz:GetPresetsResponse>{presets}</tptz:GetPresetsResponse>"
        )

    def on_ContinuousMove(self, _body):
        return self.reply("<tptz:ContinuousMoveResponse/>")

    def on_Stop(self, _body):
        return self.reply("<tptz:StopResponse/>")

    def on_GotoPreset(self, _body):
        return self.reply("<tptz:GotoPresetResponse/>")

    def on_SetPreset(self, body):
        name = re.search(r"PresetName>([^<]+)<", body).group(1)
        token = re.search(r"PresetToken>([^<]+)<", body)
        token = token.group(1) if token else str(len(self.presets) + 1)
        self.presets[token] = name
        return self.reply(
            f"<tptz:SetPresetResponse><tptz:PresetToken>{token}</tptz:PresetToken>"
            "</tptz:SetPresetResponse>"
        )

    def on_RemovePreset(self, body):
        self.presets.pop(re.search(r"PresetToken>([^<]+)<", body).group(1), None)
        return self.reply("<tptz:RemovePresetResponse/>")

    def on_GetImagingSettings(self, _body):
        fields = "".join(f"<tt:{k}>{v}</tt:{k}>" for k, v in self.image.items())
        return self.reply(
            "<timg:GetImagingSettingsResponse><timg:ImagingSettings>"
            f"{fields}</timg:ImagingSettings></timg:GetImagingSettingsResponse>"
        )

    def on_GetOptions(self, _body):
        ranges = "".join(
            f"<tt:{k}><tt:Min>0</tt:Min><tt:Max>100</tt:Max></tt:{k}>"
            for k in ("Brightness", "ColorSaturation", "Contrast", "Sharpness")
        )
        return self.reply(
            "<timg:GetOptionsResponse><timg:ImagingOptions>"
            f"{ranges}<tt:IrCutFilterModes>ON</tt:IrCutFilterModes>"
            "<tt:IrCutFilterModes>OFF</tt:IrCutFilterModes>"
            "<tt:IrCutFilterModes>AUTO</tt:IrCutFilterModes>"
            "</timg:ImagingOptions></timg:GetOptionsResponse>"
        )

    def on_SetImagingSettings(self, body):
        for key in self.image:
            found = re.search(rf"<tt:{key}>([^<]+)</tt:{key}>", body)
            if found:
                value = found.group(1)
                self.image[key] = value if key == "IrCutFilter" else float(value)
        return self.reply("<timg:SetImagingSettingsResponse/>")

    def on_GetNTP(self, _body):
        manual = (
            f"<tt:NTPManual><tt:Type>DNS</tt:Type><tt:DNSname>{self.ntp}</tt:DNSname>"
            "</tt:NTPManual>"
            if self.ntp
            else ""
        )
        return self.reply(
            "<tds:GetNTPResponse><tds:NTPInformation><tt:FromDHCP>false</tt:FromDHCP>"
            f"{manual}</tds:NTPInformation></tds:GetNTPResponse>"
        )

    def on_SetNTP(self, body):
        self.ntp = re.search(r"DNSname>([^<]+)<", body).group(1)
        return self.reply("<tds:SetNTPResponse/>")

    def on_SetSystemDateAndTime(self, body):
        spelling = unescape(re.search(r"<tt:TZ>([^<]*)</tt:TZ>", body).group(1))
        minutes = self.reads_tz(spelling)
        if minutes is None and self.tz_fault:
            return Response(400, ENVELOPE.format("<s:Fault>InvalidTimeZone</s:Fault>"))
        self.clock_mode = re.search(r"DateTimeType>([^<]+)<", body).group(1)
        written = [
            int(re.search(rf"<tt:{part}>(\d+)</tt:{part}>", body).group(1))
            for part in ("Year", "Month", "Day", "Hour", "Minute", "Second")
            if f"<tt:{part}>" in body
        ]
        if len(written) == 6:
            self.utc = datetime(*written)
        if minutes is not None:
            self.tz = self.spells_tz(minutes) if self.spells_tz else spelling
            self.zone_next = minutes
        elif self.keeps_unread_tz:
            self.tz = spelling
        return self.reply("<tds:SetSystemDateAndTimeResponse/>")

    def zones_written(self) -> list[str]:
        """The TZ of every SetSystemDateAndTime so far, in order."""

        return [
            unescape(re.search(r"<tt:TZ>([^<]*)</tt:TZ>", body).group(1))
            for action, body in self.actions
            if action == "SetSystemDateAndTime"
        ]


def bridge(site: Site):
    async def sleep(_seconds):
        await asyncio.sleep(0)

    return bridge_module.FrigateBridge(
        store=bridge_module._MemoryStore(),
        session=site,
        create_task=lambda coro, name: asyncio.get_running_loop().create_task(coro),
        time_zone=lambda: "Asia/Taipei",
        sleep=sleep,
    )


class AccessTests(unittest.TestCase):
    def test_onvif_block_first(self):
        self.assertEqual(
            control_module.camera_access(RAW, CAMERA),
            {
                "host": "192.168.2.170",
                "port": 2020,
                "username": "admin",
                "password": PASSWORD,
            },
        )

    def test_restream_credentials_are_decoded(self):
        raw = RAW.split("    onvif:")[0]
        access = control_module.camera_access(raw, CAMERA)
        self.assertEqual(
            (access["host"], access["username"], access["password"], access["port"]),
            ("192.168.2.170", "admin", PASSWORD, None),
        )

    def test_missing_camera_or_credentials(self):
        with self.assertRaises(CameraError) as caught:
            control_module.camera_access(RAW, "nope")
        self.assertEqual(caught.exception.code, "frigate_camera_not_found")
        raw = (
            "cameras:\n  gate:\n    ffmpeg:\n      inputs:\n"
            "        - path: rtsp://{FRIGATE_USER}:{FRIGATE_PASS}@192.168.1.9/live\n"
        )
        with self.assertRaises(CameraError) as caught:
            control_module.camera_access(raw, "gate")
        self.assertEqual(caught.exception.code, "camera_credentials_missing")


class FixedMountTests(unittest.TestCase):
    def test_vigi_and_insight_bodies(self):
        fixed = (
            "InSight S245ZI",
            "VIGI InSight S245ZI",
            "InSight-S245ZI",
            "insight_s245zi",
            "InSight LPR345Z",
            "InSight S385",
            "InSight S345ZI(IN) 1.8",
            "VIGI C340S",
            "VIGI C240I",
            "VIGI C440-W",
            "VIGI C340-4G",
        )
        for model in fixed:
            self.assertTrue(control_module.fixed_mount(model), model)
        free = (
            "VIGI C540V",
            "VIGI C540-W",
            "VIGI C540-4G",
            "VIGI NVR1008H",
            "VIGI NVR2016H",
            "InSight S655I",
            "InSight PTZ5425",
            "Tapo C210",
            "C210",
            "S245ZI",
            "DS-2CD2143G2-I",
            "",
        )
        for model in free:
            self.assertFalse(control_module.fixed_mount(model), model)


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_info_lists_ptz_image_and_clock(self):
        site = Site()
        info = await bridge(site).camera_info({"camera": CAMERA})
        self.assertEqual(info["camera"], CAMERA)
        self.assertEqual(info["port"], 2020)
        self.assertEqual(
            info["ptz"]["presets"],
            [{"token": "1", "name": "大門"}, {"token": "2", "name": "停車場"}],
        )
        self.assertEqual(
            info["image"]["brightness"], {"value": 50.0, "min": 0.0, "max": 100.0}
        )
        self.assertEqual(info["image"]["irCut"]["options"], ["AUTO", "ON", "OFF"])
        self.assertEqual(info["clock"]["ntp"], False)
        self.assertEqual(info["clock"]["cameraTime"], "2025-09-04T01:02:03+00:00")
        self.assertLess(info["clock"]["driftSeconds"], 0)
        # No credentials in the result.
        self.assertNotIn(PASSWORD, json.dumps(info, ensure_ascii=False))
        self.assertNotIn("s3cret", json.dumps(info))

    async def test_unsupported_imaging_is_null(self):
        info = await bridge(Site(imaging=False)).camera_info({"camera": CAMERA})
        self.assertIsNone(info["image"])
        self.assertIsNotNone(info["ptz"])

    async def test_pan_tilt_camera_keeps_both_axes(self):
        # VIGI C540V: 5xx is the body that turns; ONVIF decides.
        ptz = (await bridge(Site()).camera_info({"camera": CAMERA}))["ptz"]
        self.assertEqual((ptz["panTilt"], ptz["zoom"]), (True, True))
        reported = ptz["reported"]
        self.assertEqual(
            (reported["maker"], reported["model"], reported["node"]),
            ("TP-Link", "VIGI C540V", NODE),
        )
        self.assertEqual(
            (reported["panTilt"], reported["zoom"], reported["fixedMount"]),
            (True, True, None),
        )
        self.assertEqual(
            reported["defaults"],
            ["ContinuousPanTiltVelocitySpace", "ContinuousZoomVelocitySpace"],
        )
        self.assertIn(
            {"space": "ContinuousPanTiltVelocitySpace", "x": [-1, 1], "y": [-1, 1]},
            reported["spaces"],
        )
        self.assertIn(
            {"space": "AbsoluteZoomPositionSpace", "x": [0, 1]}, reported["spaces"]
        )

    async def test_varifocal_dome_listing_pan_tilt_only_zooms(self):
        # The InSight S245ZI (2026南港展覽館) has a zoom motor and no pan/tilt
        # motor, yet 0.1.70 reported panTilt: its node lists the spaces.
        site = Site(model="InSight S245ZI")
        b = bridge(site)
        ptz = (await b.camera_info({"camera": CAMERA}))["ptz"]
        self.assertEqual((ptz["panTilt"], ptz["zoom"]), (False, True))
        self.assertEqual(ptz["presets"][0], {"token": "1", "name": "大門"})
        # What the camera itself said stays readable from the platform.
        reported = ptz["reported"]
        self.assertEqual(
            (reported["panTilt"], reported["zoom"], reported["fixedMount"]),
            (True, True, "model"),
        )
        self.assertEqual(reported["model"], "InSight S245ZI")
        # A direction is refused without reaching the camera; zoom still moves.
        before = len(site.actions)
        with self.assertRaises(CameraError) as caught:
            await b.camera_control(
                {"camera": CAMERA, "op": "move", "direction": "left"}
            )
        self.assertEqual(caught.exception.code, "camera_unsupported")
        self.assertEqual(len(site.actions), before)
        await b.camera_control({"camera": CAMERA, "op": "move", "direction": "zoom_in"})
        self.assertEqual(
            [name for name, _body in site.actions][-2:], ["ContinuousMove", "Stop"]
        )
        self.assertIn("<tt:Zoom", site.actions[-2][1])

    async def test_fixed_body_without_nodes_still_does_not_turn(self):
        site = Site(model="InSight LPR345Z", nodes=None)
        ptz = (await bridge(site).camera_info({"camera": CAMERA}))["ptz"]
        self.assertIs(ptz["panTilt"], False)
        self.assertNotIn("zoom", ptz)
        self.assertIsNone(ptz["reported"]["spaces"])

    async def test_other_maker_listing_only_zoom_only_zooms(self):
        site = Site(maker="Dahua", model="IPC-HFW5442E-ZE", nodes=ZOOM_NODE)
        b = bridge(site)
        ptz = (await b.camera_info({"camera": CAMERA}))["ptz"]
        self.assertEqual((ptz["panTilt"], ptz["zoom"]), (False, True))
        self.assertEqual(
            (ptz["reported"]["panTilt"], ptz["reported"]["fixedMount"]), (False, None)
        )
        with self.assertRaises(CameraError):
            await b.camera_control({"camera": CAMERA, "op": "move", "direction": "up"})

    async def test_other_maker_is_left_to_onvif(self):
        # A number like a fixed VIGI body means nothing on another camera: the
        # Tapo C210 turns.
        for maker, model in (("TP-Link", "Tapo C210"), ("Dahua", "SD229")):
            ptz = (
                await bridge(Site(maker=maker, model=model)).camera_info(
                    {"camera": CAMERA}
                )
            )["ptz"]
            self.assertEqual((ptz["panTilt"], ptz["zoom"]), (True, True), model)

    async def test_axes_are_left_out_when_nodes_fail(self):
        # As before 0.1.71: the platform then shows both.
        site = Site(nodes=None)
        b = bridge(site)
        ptz = (await b.camera_info({"camera": CAMERA}))["ptz"]
        self.assertNotIn("panTilt", ptz)
        self.assertNotIn("zoom", ptz)
        self.assertEqual(len(ptz["presets"]), 2)
        self.assertEqual(ptz["reported"]["model"], "VIGI C540V")
        self.assertIsNone(ptz["reported"]["panTilt"])
        # Unknown moves.
        await b.camera_control({"camera": CAMERA, "op": "move", "direction": "left"})
        self.assertIn("ContinuousMove", [name for name, _body in site.actions])
        # Neither presets nor nodes: no PTZ section, as before.
        site.on_GetPresets = None
        self.assertIsNone((await b.camera_info({"camera": CAMERA}))["ptz"])

    async def test_axes_without_device_information(self):
        site = Site(model="InSight S245ZI", nodes=ZOOM_NODE)
        site.on_GetDeviceInformation = None
        ptz = (await bridge(site).camera_info({"camera": CAMERA}))["ptz"]
        self.assertEqual((ptz["panTilt"], ptz["zoom"]), (False, True))
        self.assertEqual(
            (ptz["reported"]["model"], ptz["reported"]["fixedMount"]), (None, None)
        )

    async def test_name_in_frigate_stands_in_for_a_model_without_a_brand(self):
        # Added as the hub suggested ("InSight-S245ZI"), should the camera's
        # ONVIF model say less than that.
        named = RAW.replace(
            "friendly_name: VIGI C540V", "friendly_name: InSight-S245ZI"
        )
        for model in ("S245ZI", ""):
            site = Site(model=model)
            site.raw = named
            ptz = (await bridge(site).camera_info({"camera": CAMERA}))["ptz"]
            self.assertEqual((ptz["panTilt"], ptz["zoom"]), (False, True), model)
            self.assertEqual(ptz["reported"]["fixedMount"], "name")
        # ONVIF naming a VIGI model is believed over the name: another camera
        # may have taken the address.
        site = Site(model="VIGI C540V")
        site.raw = named
        ptz = (await bridge(site).camera_info({"camera": CAMERA}))["ptz"]
        self.assertEqual((ptz["panTilt"], ptz["zoom"]), (True, True))
        self.assertIsNone(ptz["reported"]["fixedMount"])

    async def test_a_space_without_a_range_does_not_count(self):
        still = ptz_space("ContinuousPanTiltVelocitySpace", x=(0, 0), y=(0, 0))
        site = Site(maker="ACME", model="Z1", nodes=ptz_node(NODE, still, *ZOOM))
        ptz = (await bridge(site).camera_info({"camera": CAMERA}))["ptz"]
        self.assertEqual((ptz["panTilt"], ptz["zoom"]), (False, True))
        self.assertIn(
            {"space": "ContinuousPanTiltVelocitySpace", "x": [0, 0], "y": [0, 0]},
            ptz["reported"]["spaces"],
        )
        # One axis is enough (a tilt-only head); a space without ranges counts.
        tilt = ptz_space("ContinuousPanTiltVelocitySpace", x=(0, 0))
        bare = "<tt:ContinuousZoomVelocitySpace/>"
        site = Site(maker="ACME", model="Z1", nodes=ptz_node(NODE, tilt, bare))
        ptz = (await bridge(site).camera_info({"camera": CAMERA}))["ptz"]
        self.assertEqual((ptz["panTilt"], ptz["zoom"]), (True, True))

    async def test_reads_the_node_the_profile_uses(self):
        nodes = ptz_node("dome", *PAN_TILT, *ZOOM) + ptz_node("lens", *ZOOM)
        site = Site(maker="ACME", model="Z1", nodes=nodes, node_token="lens")
        ptz = (await bridge(site).camera_info({"camera": CAMERA}))["ptz"]
        self.assertEqual((ptz["panTilt"], ptz["zoom"]), (False, True))
        self.assertEqual(ptz["reported"]["node"], "lens")
        # A profile without a PTZConfiguration, or naming a node that is not
        # listed: every node counts, as before 0.1.71.
        for token in (None, "gone"):
            site = Site(maker="ACME", model="Z1", nodes=nodes, node_token=token)
            ptz = (await bridge(site).camera_info({"camera": CAMERA}))["ptz"]
            self.assertEqual((ptz["panTilt"], ptz["zoom"]), (True, True))
            self.assertIsNone(ptz["reported"]["node"])
            self.assertEqual(ptz["reported"]["defaults"] is None, token is None)

    async def test_info_leaves_talk_to_the_call(self):
        site = Site()
        b = bridge(site)
        info = await b.camera_info({"camera": CAMERA})
        # Unknown until someone calls: the platform shows 通話 and the call's
        # ``talk`` tells. No camera connection is opened just to ask: no go2rtc
        # probe, no talk restream.
        self.assertIsNone(info["speaker"])
        self.assertEqual(site.probes, [])
        self.assertNotIn(f"{CAMERA}_talk", site.go2rtc)
        # Not ONVIF's audio outputs: the VIGI C540V lists none, speaker and all.
        self.assertNotIn("GetAudioOutputs", [name for name, _body in site.actions])
        # A call does not change it: each call answers for itself.
        await b.webrtc({"camera": CAMERA, "offer": "v=0", "talk": True})
        self.assertIsNone((await b.camera_info({"camera": CAMERA}))["speaker"])

    async def test_move_stops_and_returns_a_frame(self):
        site = Site()
        result = await bridge(site).camera_control(
            {"camera": CAMERA, "op": "move", "direction": "left", "speed": 0.5}
        )
        names = [name for name, _body in site.actions]
        self.assertEqual(names[-2:], ["ContinuousMove", "Stop"])
        move = dict(site.actions)["ContinuousMove"]
        self.assertIn('x="-0.50" y="0.00"', move)
        self.assertIn("<tptz:ProfileToken>profile_1</tptz:ProfileToken>", move)
        self.assertTrue(result["snapshot"])
        zoom = await bridge(site).camera_control(
            {"camera": CAMERA, "op": "move", "direction": "zoom_in"}
        )
        self.assertTrue(zoom["snapshot"])
        self.assertIn("<tt:Zoom", site.actions[-2][1])
        quiet = await bridge(site).camera_control(
            {"camera": CAMERA, "op": "move", "direction": "up", "snapshot": False}
        )
        self.assertNotIn("snapshot", quiet)

    async def test_presets(self):
        site = Site()
        b = bridge(site)
        saved = await b.camera_control(
            {"camera": CAMERA, "op": "save_preset", "name": "  後門  "}
        )
        self.assertEqual(saved["token"], "3")
        self.assertIn({"token": "3", "name": "後門"}, saved["presets"])
        renamed = await b.camera_control(
            {"camera": CAMERA, "op": "save_preset", "name": "大門口", "token": "1"}
        )
        self.assertIn({"token": "1", "name": "大門口"}, renamed["presets"])
        removed = await b.camera_control(
            {"camera": CAMERA, "op": "remove_preset", "token": "2"}
        )
        self.assertNotIn("2", [p["token"] for p in removed["presets"]])
        went = await b.camera_control({"camera": CAMERA, "op": "goto", "token": "1"})
        self.assertTrue(went["snapshot"])
        with self.assertRaises(bridge_module.FrigateError):
            await b.camera_control(
                {"camera": CAMERA, "op": "save_preset", "name": "\x07"}
            )

    async def test_image_keeps_schema_order(self):
        site = Site()
        result = await bridge(site).camera_control(
            {
                "camera": CAMERA,
                "op": "image",
                "image": {"sharpness": 70, "brightness": 60, "irCut": "OFF"},
            }
        )
        body = dict(site.actions)["SetImagingSettings"]
        self.assertLess(body.index("Brightness"), body.index("IrCutFilter"))
        self.assertLess(body.index("IrCutFilter"), body.index("Sharpness"))
        self.assertIn("<timg:ForcePersistence>true", body)
        self.assertEqual(result["image"]["brightness"]["value"], 60.0)
        self.assertEqual(result["image"]["irCut"]["value"], "OFF")

    async def test_clock_ntp_and_manual(self):
        site = Site()
        b = bridge(site)
        result = await b.camera_control({"camera": CAMERA, "op": "clock", "ntp": True})
        self.assertEqual(site.ntp, control_module.DEFAULT_NTP)
        self.assertEqual(result["clock"]["ntp"], True)
        self.assertEqual(result["clock"]["server"], control_module.DEFAULT_NTP)
        self.assertIn(
            "<tt:TZ>UTC-8</tt:TZ>", dict(site.actions)["SetSystemDateAndTime"]
        )
        self.assertNotIn("<tt:Year>", dict(site.actions)["SetSystemDateAndTime"])
        await b.camera_control({"camera": CAMERA, "op": "clock", "ntp": False})
        self.assertEqual(site.clock_mode, "Manual")
        self.assertIn("<tt:Year>", dict(site.actions)["SetSystemDateAndTime"])
        # One write each: the camera's local time was already in the hub's zone.
        self.assertEqual(site.zones_written(), ["UTC-8", "UTC-8"])

    async def test_info_gives_the_time_the_picture_shows(self):
        # A camera whose zone was never set: its UTC clock is right, but the
        # picture prints UTC (南港展覽館 InSight S385, 2026-12-07).
        site = Site()
        site.tz, site.zone = "GMT+0GMT", 0
        clock = (await bridge(site).camera_info({"camera": CAMERA}))["clock"]
        self.assertEqual(clock["cameraTime"], "2025-09-04T01:02:03+00:00")
        self.assertEqual(clock["localTime"], "2025-09-04T01:02:03")
        self.assertEqual(
            (clock["zoneOffsetMinutes"], clock["hubOffsetMinutes"]), (0, 480)
        )
        self.assertEqual(clock["timeZone"], "GMT+0GMT")
        site.zone = 480
        clock = (await bridge(site).camera_info({"camera": CAMERA}))["clock"]
        self.assertEqual(clock["localTime"], "2025-09-04T09:02:03")
        self.assertEqual(clock["zoneOffsetMinutes"], 480)

    async def test_info_without_local_time_leaves_the_zone_unknown(self):
        site = Site()
        site.local_time = False
        clock = (await bridge(site).camera_info({"camera": CAMERA}))["clock"]
        self.assertEqual(clock["cameraTime"], "2025-09-04T01:02:03+00:00")
        self.assertIsNone(clock["localTime"])
        self.assertIsNone(clock["zoneOffsetMinutes"])
        self.assertEqual(clock["hubOffsetMinutes"], 480)

    async def sync(self, site: Site, *, ntp: bool = False) -> dict:
        result = await bridge(site).camera_control(
            {"camera": CAMERA, "op": "clock", "ntp": ntp}
        )
        return result["clock"]

    async def test_sync_moves_a_camera_that_prints_utc_to_the_hub_zone(self):
        site = Site()
        site.tz, site.zone = "UTC0", 0
        clock = await self.sync(site)
        self.assertEqual(site.zones_written(), ["UTC-8"])
        self.assertEqual(clock["zone"]["applied"], True)
        self.assertEqual(clock["zone"]["wantedMinutes"], 480)
        self.assertEqual(
            clock["zone"]["tried"], [{"tz": "UTC-8", "offsetMinutes": 480}]
        )
        self.assertEqual(clock["zoneOffsetMinutes"], 480)
        # The picture now shows the hub's time, eight hours past its UTC clock.
        shown = datetime.fromisoformat(clock["localTime"])
        self.assertEqual(shown - site.utc, timedelta(hours=8))
        self.assertLess(
            abs(site.utc - datetime.now(UTC).replace(tzinfo=None)), timedelta(seconds=5)
        )
        self.assertLess(abs(clock["driftSeconds"]), 5)

    async def test_sync_tries_spellings_until_the_local_time_is_right(self):
        # Reads only the spelling it writes itself; another one is answered
        # without a fault and changes nothing.
        site = Site()
        site.reads_tz, site.spells_tz = reads_gmt_only, gmt_spelling
        site.tz, site.zone = "GMT+0GMT", 0
        clock = await self.sync(site)
        self.assertEqual(site.zones_written(), ["UTC-8", "GMT-8GMT"])
        self.assertEqual(
            clock["zone"]["tried"],
            [
                {"tz": "UTC-8", "offsetMinutes": 0},
                {"tz": "GMT-8GMT", "offsetMinutes": 480},
            ],
        )
        self.assertEqual(clock["zone"]["applied"], True)
        self.assertEqual(
            (clock["timeZone"], clock["zoneOffsetMinutes"]), ("GMT-8GMT", 480)
        )

    async def test_sync_with_ntp_checks_the_zone_too(self):
        site = Site()
        site.reads_tz, site.spells_tz = reads_gmt_only, gmt_spelling
        site.tz, site.zone = "GMT+0GMT", 0
        clock = await self.sync(site, ntp=True)
        self.assertEqual(site.zones_written(), ["UTC-8", "GMT-8GMT"])
        self.assertEqual((clock["ntp"], clock["zoneOffsetMinutes"]), (True, 480))
        # NTP keeps the camera's own clock: only the mode and zone are written.
        self.assertEqual(site.utc, datetime(2025, 9, 4, 1, 2, 3))
        self.assertEqual([a for a, _ in site.actions].count("SetNTP"), 1)

    async def test_sync_writes_a_cameras_own_spelling_first_when_it_shows_one(self):
        # GMT+09:00 beside a local time nine hours ahead: the everyday sign.
        site = Site()
        site.reads_tz = reads_everyday
        site.tz, site.zone = "GMT+09:00", 540
        clock = await self.sync(site)
        self.assertEqual(site.zones_written(), ["GMT+08:00"])
        self.assertEqual(clock["zone"]["applied"], True)

    async def test_sync_turns_to_the_everyday_sign_once_the_camera_shows_it(self):
        site = Site()
        site.reads_tz = reads_everyday
        site.tz, site.zone = "UTC+00:00", 0
        clock = await self.sync(site)
        # UTC-08:00 put it eight hours behind UTC: it reads the sign the
        # everyday way, so no further POSIX spelling is written.
        self.assertEqual(site.zones_written(), ["UTC-8", "UTC-08:00", "UTC+08:00"])
        self.assertEqual(
            [t["offsetMinutes"] for t in clock["zone"]["tried"]], [0, -480, 480]
        )
        self.assertEqual(clock["zone"]["applied"], True)
        self.assertEqual(clock["zoneOffsetMinutes"], 480)

    async def test_sync_puts_back_the_zone_of_a_camera_it_only_moved_wrong(self):
        # Reads one spelling, the mirrored way, and its own.
        site = Site()
        site.reads_tz = {"UTC-8": -480, "GMT+0GMT": 0}.get
        site.tz, site.zone = "GMT+0GMT", 0
        clock = await self.sync(site)
        written = site.zones_written()
        self.assertEqual(written[:2], ["UTC-8", "UTC+8"])
        self.assertEqual(written[-1], "GMT+0GMT")
        self.assertEqual(clock["zone"]["applied"], False)
        self.assertEqual(
            clock["zone"]["tried"][0], {"tz": "UTC-8", "offsetMinutes": -480}
        )
        # Not left sixteen hours from the hub: as it was found.
        self.assertEqual(
            (clock["timeZone"], clock["zoneOffsetMinutes"]), ("GMT+0GMT", 0)
        )

    async def test_sync_stops_trying_spellings_on_a_slow_camera(self):
        site = Site()
        site.reads_tz, site.keeps_unread_tz = reads_nothing, True
        site.tz, site.zone = "GMT+0GMT", 0
        ticks = iter(range(0, 10_000, 15))
        with mock.patch.object(clock_module, "_monotonic", lambda: next(ticks)):
            clock = await self.sync(site)
        # 15 s a spelling: the third would start past the 20 s budget.
        self.assertEqual(site.zones_written(), ["UTC-8", "GMT-8GMT", "UTC-8"])
        self.assertEqual(len(clock["zone"]["tried"]), 2)
        self.assertEqual(clock["zone"]["applied"], False)

    async def test_sync_says_when_no_spelling_moves_the_local_time(self):
        site = Site()
        site.reads_tz, site.keeps_unread_tz = reads_nothing, True
        site.tz, site.zone = "GMT+0GMT", 0
        clock = await self.sync(site)
        written = site.zones_written()
        self.assertEqual(
            written[:-1],
            ["UTC-8", "GMT-8GMT", "CST-8", "GMT-8", "GMT-08:00", "GMT+8GMT"],
        )
        # The spelling every earlier version wrote is the one left behind.
        self.assertEqual(written[-1], "UTC-8")
        self.assertEqual(clock["zone"]["applied"], False)
        self.assertEqual([t["offsetMinutes"] for t in clock["zone"]["tried"]], [0] * 6)
        self.assertEqual((clock["timeZone"], clock["zoneOffsetMinutes"]), ("UTC-8", 0))
        # Its page is not a TP-Link one: nothing more to try.
        self.assertEqual(clock["zone"]["page"], "camera_web_unsupported")
        # The clock itself was set all the same.
        self.assertLess(abs(clock["driftSeconds"]), 5)

    async def test_sync_writes_the_zone_as_the_cameras_page_does_when_onvif_cannot(
        self,
    ):
        # An InSight whose ONVIF takes the time but no zone, in any spelling.
        site = Site()
        site.reads_tz, site.page = reads_nothing, True
        site.tz, site.zone = "GMT+0GMT", 0
        clock = await self.sync(site)
        self.assertEqual(len(site.zones_written()), 7)
        self.assertEqual(
            site.page_calls,
            [
                {
                    "method": "set",
                    "system": {
                        "basic": {
                            "timezone": "UTC%2B08%3A00",
                            "zone_id": "Asia%2FTaipei",
                        }
                    },
                }
            ],
        )
        zone = clock["zone"]
        self.assertEqual(
            (zone["applied"], zone["page"], zone["pageOffsetMinutes"]),
            (True, "written", 480),
        )
        self.assertEqual(
            (clock["timeZone"], clock["zoneOffsetMinutes"]), ("GMT-8GMT", 480)
        )
        self.assertNotIn(PASSWORD, json.dumps(clock))

    async def test_sync_does_not_open_the_page_when_onvif_set_the_zone(self):
        site = Site()
        site.page = True
        site.tz, site.zone = "GMT+0GMT", 0
        clock = await self.sync(site)
        self.assertEqual(site.page_calls, [])
        self.assertNotIn("page", clock["zone"])

    async def test_page_is_not_tried_with_another_users_password(self):
        # Only admin signs in to the page; a wrong login counts toward a lock.
        site = Site()
        site.page = True
        control = types.SimpleNamespace(
            access={"host": "192.168.2.170", "username": "viewer", "password": "x"}
        )
        report = {"wantedMinutes": 480, "applied": False, "tried": []}
        result = await bridge(site)._zone_by_page(CAMERA, control, report)
        self.assertEqual(result, {**report, "page": "not_admin"})
        self.assertEqual(site.actions, [])
        self.assertEqual(site.page_calls, [])

    async def test_page_refusing_the_password_leaves_the_zone_as_reported(self):
        # The page's password was changed by hand: Frigate's no longer signs in.
        site = Site()
        site.page = True
        control = types.SimpleNamespace(
            access={
                "host": "192.168.2.170",
                "username": "admin",
                "password": "changed-by-hand",
            }
        )
        report = {"wantedMinutes": 480, "applied": False, "tried": []}
        result = await bridge(site)._zone_by_page(CAMERA, control, report)
        self.assertEqual(result, {**report, "page": "camera_auth_failed"})
        self.assertEqual(site.page_calls, [])

    async def test_activation_writes_the_zone_as_the_page_does_when_onvif_cannot(self):
        site = Site()
        site.page = True
        site.tz, site.zone = "GMT+0GMT", 0
        b = bridge(site)

        async def activate(session, host, password, **kwargs):
            return {
                "host": host,
                "username": "admin",
                "activated": True,
                "clock": True,
                "zone": zone,
                "method": "web",
            }

        saved = bridge_module.vigi_activate
        bridge_module.vigi_activate = activate
        try:
            zone = False
            failed = await b.activate({"host": "192.168.2.170", "password": PASSWORD})
            calls = len(site.page_calls)
            zone = True
            fine = await b.activate({"host": "192.168.2.170", "password": PASSWORD})
        finally:
            bridge_module.vigi_activate = saved
        self.assertEqual((failed["zone"], calls), ("page", 1))
        self.assertEqual(
            site.page_calls[0]["system"]["basic"]["zone_id"], "Asia%2FTaipei"
        )
        # A zone that took over ONVIF needs nothing from the page.
        self.assertEqual((fine["zone"], len(site.page_calls)), (True, 1))

    async def test_sync_writes_once_when_the_camera_reports_no_local_time(self):
        site = Site()
        site.local_time = False
        site.reads_tz = reads_nothing
        clock = await self.sync(site)
        self.assertEqual(site.zones_written(), ["UTC-8"])
        self.assertIsNone(clock["zone"]["applied"])
        self.assertEqual(
            clock["zone"]["tried"], [{"tz": "UTC-8", "offsetMinutes": None}]
        )
        self.assertIsNone(clock["zoneOffsetMinutes"])

    async def test_sync_passes_over_a_spelling_the_camera_refuses(self):
        site = Site()
        site.reads_tz, site.spells_tz, site.tz_fault = (
            reads_gmt_only,
            gmt_spelling,
            True,
        )
        site.tz, site.zone = "GMT+0GMT", 0
        clock = await self.sync(site)
        self.assertEqual(
            clock["zone"]["tried"],
            [
                {"tz": "UTC-8", "refused": True},
                {"tz": "GMT-8GMT", "offsetMinutes": 480},
            ],
        )
        self.assertEqual(clock["zone"]["applied"], True)

    async def test_sync_fails_when_the_camera_refuses_every_spelling(self):
        site = Site()
        site.reads_tz, site.tz_fault = reads_nothing, True
        with self.assertRaises(CameraError) as caught:
            await self.sync(site)
        self.assertEqual(caught.exception.code, "camera_onvif_failed")
        # A camera already in UTC+8 the POSIX way: only POSIX spellings.
        self.assertEqual(site.zones_written(), ["UTC-8", "CST-8", "GMT-8", "GMT-08:00"])
        # Nothing was accepted: the camera's clock is as it was.
        self.assertEqual(site.utc, datetime(2025, 9, 4, 1, 2, 3))

    async def test_sync_waits_for_a_camera_that_moves_its_local_time_late(self):
        site = Site()
        site.tz, site.zone, site.zone_lag = "UTC0", 0, 1
        clock = await self.sync(site)
        self.assertEqual(site.zones_written(), ["UTC-8"])
        self.assertEqual(
            clock["zone"]["tried"], [{"tz": "UTC-8", "offsetMinutes": 480}]
        )

    async def test_sync_signs_later_requests_with_the_new_camera_time(self):
        # The camera's clock jumps a year ahead on the first write; a token
        # still carrying the old time would be rejected by a real camera.
        site = Site()
        site.reads_tz, site.spells_tz = reads_gmt_only, gmt_spelling
        site.tz, site.zone = "GMT+0GMT", 0
        await self.sync(site)
        writes = [
            body for action, body in site.actions if action == "SetSystemDateAndTime"
        ]
        created = [
            re.search(r"<Created[^>]*>([^<]+)<", body).group(1) for body in writes
        ]
        self.assertTrue(created[0].startswith("2025-09-04T01:02:"))
        self.assertTrue(created[1].startswith(str(datetime.now(UTC).year)))

    async def test_quality_lists_supported_sizes_and_rewrites_encoder(self):
        site = Site()
        info = await bridge(site).camera_info({"camera": CAMERA})
        main, sub = info["quality"]
        self.assertEqual(
            (main["name"], main["width"], main["height"]), ("主串流", 2560, 1440)
        )
        self.assertEqual(main["resolutions"], [[2560, 1440], [1920, 1080], [1280, 720]])
        self.assertEqual(
            (main["fpsRange"], main["bitrateRange"]), ([1, 25], [256, 4096])
        )
        self.assertEqual((sub["name"], sub["resolutions"]), ("子串流", [[640, 360]]))
        result = await bridge(site).camera_control(
            {
                "camera": CAMERA,
                "op": "quality",
                "profile": "profile_1",
                "quality": {"width": 1920, "height": 1080, "bitrate": 3072},
            }
        )
        body = dict(site.actions)["SetVideoEncoderConfiguration"]
        # The whole configuration goes back, with only the changed fields.
        self.assertIn('token="enc_1"', body)
        self.assertIn(">enc<", body)
        self.assertIn(">15<", body)
        self.assertEqual(
            site.encoders[0], {"w": 1920, "h": 1080, "fps": 15, "kbps": 3072}
        )
        self.assertEqual(result["quality"][0]["width"], 1920)

    async def test_webrtc_answers_from_go2rtc(self):
        site = Site()
        b = bridge(site)
        live = await b.webrtc({"camera": CAMERA, "offer": "v=0\r\nm=video 9"})
        self.assertEqual(
            (live["quality"], live["qualities"], live["talk"]),
            ("sub", ["main", "sub"], False),
        )
        self.assertEqual(site.offers[-1][0], f"{CAMERA}_sub")
        self.assertTrue(live["answer"].startswith("v=0"))
        main = await b.webrtc({"camera": CAMERA, "offer": "v=0", "quality": "main"})
        self.assertEqual((main["quality"], site.offers[-1][0]), ("main", CAMERA))
        # Talking opens a restream with the camera's backchannel left on.
        talk = await b.webrtc({"camera": CAMERA, "offer": "v=0", "talk": True})
        self.assertTrue(talk["talk"])
        self.assertEqual(site.offers[-1][0], f"{CAMERA}_talk")
        source = site.go2rtc[f"{CAMERA}_talk"]
        self.assertTrue(source.endswith("/stream2"))
        self.assertNotIn("#", source)
        self.assertNotIn(PASSWORD, json.dumps(talk))
        # go2rtc still answers sendrecv; the camera it connected has no
        # backchannel, so the microphone would go nowhere.
        site.backchannel = False
        no_talk = await b.webrtc({"camera": CAMERA, "offer": "v=0", "talk": True})
        self.assertIn("a=sendrecv", no_talk["answer"])
        self.assertFalse(no_talk["talk"])
        # Told by the call's own connection, without a probe dialling again.
        self.assertEqual(site.probes, [])
        with self.assertRaises(bridge_module.FrigateError):
            await b.webrtc({"camera": CAMERA, "offer": "nope"})

    async def test_talk_falls_back_to_the_answer_when_go2rtc_lists_nothing(self):
        site = Site()
        site.backchannel = False
        site.listing = False
        offer = {"camera": CAMERA, "offer": "v=0", "talk": True}
        self.assertTrue((await bridge(site).webrtc(offer))["talk"])

    def test_backchannel_from_go2rtc_medias(self):
        backchannel = bridge_module.backchannel
        video = "video, recvonly, H264"
        self.assertTrue(
            backchannel({"producers": [{"medias": [video, "audio, sendonly, PCMA"]}]})
        )
        self.assertFalse(
            backchannel({"producers": [{"medias": [video, "audio, recvonly, PCMA"]}]})
        )
        # Not connected, or not go2rtc's shape: nothing is known.
        for stream in ({"producers": [{"url": "rtsp://cam"}]}, {"producers": None}, {}):
            self.assertIsNone(backchannel(stream))
        self.assertIsNone(backchannel(None))

    async def test_changed_password(self):
        site = Site(password="changed")
        with self.assertRaises(CameraError) as caught:
            await bridge(site).camera_info({"camera": CAMERA})
        self.assertEqual(caught.exception.code, "camera_auth_failed")
        self.assertIn("重新加入", caught.exception.message)


def quality(profile: str, width: int, height: int) -> dict:
    return {
        "camera": CAMERA,
        "op": "quality",
        "profile": profile,
        "quality": {"width": width, "height": height},
    }


class StreamNameTests(unittest.IsolatedAsyncioTestCase):
    """Frigate's live stream names follow 畫質; the MAX'Is App shows them."""

    def site(self) -> Site:
        site = Site()
        site.raw = NAMED
        return site

    async def test_quality_change_renames_the_streams_in_one_ordered_write(self):
        site = self.site()
        result = await bridge(site).camera_control(quality("profile_1", 1920, 1080))
        sub = f"{CAMERA}_sub"
        self.assertEqual(result["liveStreams"], {"1080P": CAMERA, "360P": sub})
        self.assertFalse(result["restarting"])
        self.assertEqual(len(site.config_sets), 1)
        pairs, body = site.config_sets[0]
        prefix = f"cameras.{CAMERA}.live.streams"
        # Dropped, then written again: the main stream stays first.
        self.assertEqual(
            pairs,
            [(prefix, ""), (f"{prefix}.1080P", CAMERA), (f"{prefix}.360P", sub)],
        )
        self.assertEqual(body, {"requires_restart": 0})
        self.assertEqual(
            list(site.live_streams().items()), [("1080P", CAMERA), ("360P", sub)]
        )
        self.assertEqual(site.restarts, 0)

    async def test_camera_info_catches_changes_made_on_the_camera(self):
        site = self.site()
        site.encoders[0].update(w=1920, h=1080)  # on the camera's own page
        b = bridge(site)
        await b.camera_info({"camera": CAMERA})
        self.assertEqual(list(site.live_streams()), ["1080P", "360P"])
        # Names that already fit cost no address lookup and no write.
        site.actions.clear()
        await b.camera_info({"camera": CAMERA})
        self.assertEqual(len(site.config_sets), 1)
        self.assertNotIn("GetStreamUri", [name for name, _body in site.actions])

    async def test_bitrate_only_changes_nothing_in_frigate(self):
        site = Site()
        site.raw = NAMED.replace("1440P:", "2K:")
        result = await bridge(site).camera_control(
            {**quality("profile_1", 0, 0), "quality": {"bitrate": 3072}}
        )
        self.assertEqual(site.encoders[0]["kbps"], 3072)
        self.assertNotIn("liveStreams", result)
        self.assertFalse(result["restarting"])
        self.assertEqual(site.config_sets, [])
        self.assertNotIn("GetStreamUri", [name for name, _body in site.actions])

    async def test_names_someone_chose_and_other_streams_stay(self):
        site = Site()
        site.raw = NAMED.replace("1440P:", "高畫質:") + f"        門口: {CAMERA}_talk\n"
        await bridge(site).camera_control(quality("profile_2", 1280, 720))
        self.assertEqual(
            list(site.live_streams().items()),
            [("高畫質", CAMERA), ("720P", f"{CAMERA}_sub"), ("門口", f"{CAMERA}_talk")],
        )

    async def test_same_shape_keeps_detect_and_frigate_running(self):
        site = self.site()
        b = bridge(site)
        result = await b.camera_control(quality("profile_2", 1280, 720))
        # The main stream also gets the platform's name (2560×1440 is 2K).
        self.assertEqual(result["liveStreams"], {"2K": CAMERA, "720P": f"{CAMERA}_sub"})
        self.assertFalse(result["restarting"])
        self.assertIsNone(b.active)
        detect = yaml.safe_load(site.raw)["cameras"][CAMERA]["detect"]
        self.assertEqual((detect["width"], detect["height"]), (640, 360))

    async def test_a_reshaped_detect_stream_restarts_frigate_with_its_size(self):
        site = self.site()
        b = bridge(site)
        result = await b.camera_control(quality("profile_2", 640, 480))
        self.assertTrue(result["restarting"])
        self.assertEqual(result["liveStreams"], {"2K": CAMERA, "480P": f"{CAMERA}_sub"})
        await b.active
        (job,) = b.jobs.values()
        self.assertEqual((job["kind"], job["state"]), ("configure", "completed"))
        self.assertEqual(job["label"], "VIGI C540V")
        self.assertEqual(job["result"]["detect"], {"width": 640, "height": 480})
        _pairs, body = site.config_sets[-1]
        self.assertEqual(
            body,
            {
                "requires_restart": 1,
                "config_data": {
                    "cameras": {CAMERA: {"detect": {"width": 640, "height": 480}}}
                },
            },
        )
        self.assertEqual(site.restarts, 1)

    async def test_a_refused_rename_still_saves_the_camera(self):
        site = self.site()
        site.reject_config = True
        with self.assertLogs(bridge_module._LOGGER, "WARNING"):
            result = await bridge(site).camera_control(quality("profile_1", 1920, 1080))
        self.assertEqual(site.encoders[0]["w"], 1920)
        self.assertEqual(result["quality"][0]["width"], 1920)
        self.assertNotIn("liveStreams", result)
        self.assertEqual(list(site.live_streams()), ["1440P", "360P"])


if __name__ == "__main__":
    unittest.main()

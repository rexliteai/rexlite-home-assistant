"""Camera-side settings over ONVIF: PTZ, presets, image and clock.

The hub already holds every Frigate camera's credentials in Frigate's own
configuration file, so it reads them from Frigate's local ``/api/config/raw``
for the request at hand instead of asking the installer again or keeping a
second copy. They never appear in a result, a log or an error message.

Movement is a short ``ContinuousMove`` followed by ``Stop`` on the hub: a
nudge from the cloud then never keeps the camera turning when the tunnel
drops between "move" and "stop".
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import tostring
from xml.sax.saxutils import escape

from .camera_probe import (
    ONVIF_PORTS,
    CameraError,
    OnvifClient,
    _first,
    _first_child_path,
    _int,
    _local,
    _text,
    split_credentials,
)
from .vigi_setup import posix_tz

MEDIA_NS = "http://www.onvif.org/ver10/media/wsdl"
PTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
IMAGING_NS = "http://www.onvif.org/ver20/imaging/wsdl"
DEVICE_NS = "http://www.onvif.org/ver10/device/wsdl"
SCHEMA_NS = "http://www.onvif.org/ver10/schema"
# Taiwan's national time service; cameras elsewhere can still use any server.
DEFAULT_NTP = "time.stdtime.gov.tw"
MAX_PRESETS = 64
IMAGE_FIELDS = (
    # (result key, ONVIF element); ImagingSettings20 puts IrCutFilter between
    # Contrast and Sharpness.
    ("brightness", "Brightness"),
    ("saturation", "ColorSaturation"),
    ("contrast", "Contrast"),
    ("sharpness", "Sharpness"),
)
IR_CUT_MODES = ("AUTO", "ON", "OFF")
_PAN_TILT_SPACES = {
    "ContinuousPanTiltVelocitySpace",
    "AbsolutePanTiltPositionSpace",
    "RelativePanTiltTranslationSpace",
}
_ZOOM_SPACES = {
    "ContinuousZoomVelocitySpace",
    "AbsoluteZoomPositionSpace",
    "RelativeZoomTranslationSpace",
}
MAX_PTZ_SPACES = 12
# TP-Link VIGI / InSight model numbers name the body: 2xx dome, 3xx bullet,
# 4xx turret, all mounted fixed; 5xx (VIGI C540V) is the one that turns. A
# varifocal one (InSight S245ZI, LPR345Z) has a zoom motor and so a PTZ
# service, and may list pan/tilt spaces it cannot use. Tapo numbers differ
# (a Tapo C210 turns), so the name must say VIGI or InSight.
_VIGI_MODEL = re.compile(r"vigi|insight", re.IGNORECASE)
_FIXED_BODY = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{1,4}[234]\d{2}(?!\d)")
DIRECTIONS = {
    "up": (0.0, 1.0, 0.0),
    "down": (0.0, -1.0, 0.0),
    "left": (-1.0, 0.0, 0.0),
    "right": (1.0, 0.0, 0.0),
    "zoom_in": (0.0, 0.0, 1.0),
    "zoom_out": (0.0, 0.0, -1.0),
}


def _yaml(text: str) -> dict:
    import yaml

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _url_credentials(value: Any, host: str) -> tuple[str, str] | None:
    for item in value if isinstance(value, list) else [value]:
        text = str(item or "").split("#", 1)[0].strip()
        if "{" in text:
            continue  # Frigate environment variables are not ours to expand.
        with contextlib.suppress(ValueError, CameraError):
            parts = urlsplit(text)
            if parts.hostname == host and parts.username:
                _bare, user, password = split_credentials(text)
                return user, password
    return None


def camera_access(raw: str, camera: str) -> dict:
    """Host, ONVIF port and credentials of a Frigate camera, from its config.

    Order: the camera's ``onvif`` block, its go2rtc restreams (percent-encoded
    URLs), then its own ffmpeg inputs (credentials as typed).
    """

    config = _yaml(raw)
    cameras = config.get("cameras") if isinstance(config.get("cameras"), dict) else {}
    current = cameras.get(camera)
    if not isinstance(current, dict):
        raise CameraError("frigate_camera_not_found", "Frigate 已沒有這台攝影機")
    onvif = current.get("onvif") if isinstance(current.get("onvif"), dict) else {}
    go2rtc = config.get("go2rtc") if isinstance(config.get("go2rtc"), dict) else {}
    streams = go2rtc.get("streams") if isinstance(go2rtc.get("streams"), dict) else {}
    ffmpeg = current.get("ffmpeg") if isinstance(current.get("ffmpeg"), dict) else {}
    inputs = [
        str(i.get("path") or "")
        for i in ffmpeg.get("inputs") or []
        if isinstance(i, dict)
    ]

    host = str(onvif.get("host") or "")
    for path in inputs if not host else []:
        with contextlib.suppress(ValueError):
            parsed = urlsplit(path)
            sources = streams.get(parsed.path.strip("/"), [])
            for item in [path, *(sources if isinstance(sources, list) else [sources])]:
                candidate = urlsplit(str(item or "")).hostname or ""
                if candidate and candidate not in ("127.0.0.1", "localhost"):
                    host = candidate
                    break
        if host:
            break
    if not host:
        raise CameraError("camera_unreachable", "找不到這台攝影機的 IP")

    user, password = str(onvif.get("user") or ""), str(onvif.get("password") or "")
    if not user or "{" in user + password:
        user = password = ""
        restreams = [urlsplit(p).path.strip("/") for p in inputs]
        sources = [
            streams[n] for n in [camera, f"{camera}_sub", *restreams] if n in streams
        ]
        for value in [*sources, *inputs]:
            found = _url_credentials(value, host)
            if found:
                user, password = found
                break
    if not user:
        raise CameraError(
            "camera_credentials_missing",
            "找不到攝影機帳密，請移除後重新加入這台攝影機",
        )
    port = _int(str(onvif.get("port") or ""))
    return {"host": host, "port": port, "username": user, "password": password}


def stream_sources(raw: str, camera: str) -> dict[str, str]:
    """go2rtc restreams of a camera → their camera URL (credentials included).

    ``main`` is the camera's own restream, ``sub`` the ``_sub`` one; the
    fragment (``#backchannel=0`` and the like) is dropped.
    """

    config = _yaml(raw)
    go2rtc = config.get("go2rtc") if isinstance(config.get("go2rtc"), dict) else {}
    streams = go2rtc.get("streams") if isinstance(go2rtc.get("streams"), dict) else {}
    found: dict[str, str] = {}
    for key, name in (("main", camera), ("sub", f"{camera}_sub")):
        value = streams.get(name)
        first = value[0] if isinstance(value, list) and value else value
        if isinstance(first, str) and first.startswith(("rtsp://", "rtsps://")):
            found[key] = first.split("#", 1)[0]
    return found


def fixed_mount(model: str) -> bool:
    """A TP-Link VIGI / InSight body without a pan/tilt motor, by model name."""

    return bool(_VIGI_MODEL.search(model) and _FIXED_BODY.search(model))


def _range(space: Any, name: str) -> list[float] | None:
    """A space's ``XRange`` / ``YRange`` as [min, max]; None when not given."""

    low = _number(_text(_first_child_path(space, (name, "Min"))))
    high = _number(_text(_first_child_path(space, (name, "Max"))))
    return None if low is None or high is None else [low, high]


def _spaces(nodes: list[Any]) -> list[dict]:
    """The pan/tilt and zoom spaces the nodes list, with their ranges."""

    found = []
    for node in nodes:
        for element in node.iter():
            name = _local(element.tag)
            if name not in _PAN_TILT_SPACES | _ZOOM_SPACES:
                continue
            space: dict[str, Any] = {"space": name, "x": _range(element, "XRange")}
            if name in _PAN_TILT_SPACES:
                space["y"] = _range(element, "YRange")
            found.append(space)
    return found


def _usable(space: dict) -> bool:
    """False for a space whose every range is a single point: nowhere to go."""

    ranges = [r for r in (space.get("x"), space.get("y")) if r is not None]
    return not ranges or any(low != high for low, high in ranges)


class CameraControl:
    """One camera's ONVIF services, found once per request."""

    def __init__(
        self, session: Any, access: dict, *, seconds: float = 6, label: str = ""
    ) -> None:
        self.session = session
        self.access = access
        self.seconds = seconds
        # What Frigate calls the camera: the model the hub suggested when it
        # was added, unless the installer typed another name.
        self.label = label
        self.client: OnvifClient | None = None
        self.urls: dict[str, str] = {}
        self.profile = ""
        self.source = ""

    async def connect(self) -> None:
        host, username, password = (
            self.access["host"],
            self.access["username"],
            self.access["password"],
        )
        ports = [self.access["port"]] if self.access.get("port") else []
        failure: CameraError | None = None
        for port in dict.fromkeys([*ports, *ONVIF_PORTS]):
            client = OnvifClient(
                self.session, host, port, username, password, seconds=self.seconds
            )
            try:
                await client.sync_clock()
                root = await client.call(
                    client.device_url,
                    f"{DEVICE_NS}/GetCapabilities",
                    "<tds:GetCapabilities><tds:Category>All</tds:Category>"
                    "</tds:GetCapabilities>",
                )
            except CameraError as err:
                if err.code == "camera_auth_failed":
                    raise CameraError(
                        "camera_auth_failed",
                        "攝影機帳密已變更，請移除後重新加入這台攝影機",
                    ) from None
                failure = err
                continue
            self.client = client
            for service in ("Media", "PTZ", "Imaging"):
                url = client._local_url(_text(root, service, "XAddr"))
                if url:
                    self.urls[service] = url
            break
        if self.client is None:
            raise failure or CameraError(
                "camera_unreachable", f"無法連線到攝影機 {host}"
            )
        media = self.urls.get("Media", self.client.device_url)
        profiles = await self.client.profiles(media)
        if profiles:
            self.profile, self.source = profiles[0]["token"], profiles[0]["source"]

    async def _call(self, service: str, namespace: str, name: str, body: str) -> Any:
        assert self.client is not None
        url = self.urls.get(service)
        if not url:
            raise CameraError("camera_unsupported", "攝影機不支援此功能")
        prefix = {
            PTZ_NS: "tptz",
            IMAGING_NS: "timg",
            DEVICE_NS: "tds",
            MEDIA_NS: "trt",
        }[namespace]
        return await self.client.call(
            url,
            f"{namespace}/{name}",
            f'<{prefix}:{name} xmlns:{prefix}="{namespace}">{body}</{prefix}:{name}>',
        )

    # PTZ -------------------------------------------------------------------

    async def presets(self) -> list[dict]:
        root = await self._call("PTZ", PTZ_NS, "GetPresets", self._profile_xml())
        found = []
        for element in root.iter():
            if _local(element.tag) != "Preset" or not element.get("token"):
                continue
            token = element.get("token")[:64]
            name = _text(_first_child_path(element, ("Name",)))[:40] or token
            found.append({"token": token, "name": name})
            if len(found) >= MAX_PRESETS:
                break
        return found

    async def _ptz_configuration(self) -> Any:
        """The PTZConfiguration of the profile every PTZ request names."""

        root = await self._call("Media", MEDIA_NS, "GetProfiles", "")
        for element in root.iter():
            if _local(element.tag) == "Profiles" and element.get("token") == (
                self.profile
            ):
                return _first_child_path(element, ("PTZConfiguration",))
        return None

    async def ptz_axes(self) -> dict:
        """Whether the camera turns and zooms, and what it said about it.

        ``panTilt`` / ``zoom`` are left out when the camera does not answer
        ``GetNodes``: the platform then shows both, as for an older hub.
        ``reported`` is what the decision was made from, so a wrong one can be
        told from the platform: the model, the node read, the spaces it lists,
        the default spaces of the profile's PTZConfiguration (Frigate goes by
        those), ONVIF's own answer and whether the model overruled it.

        - The node is the one the profile's PTZConfiguration names; every node
          when that cannot be told.
        - A space whose ranges are single points does not count.
        - A fixed-mount VIGI / InSight body never turns, whatever its node
          lists (``fixed_mount``). The model only ever takes pan/tilt away.
          When ONVIF's model names no VIGI / InSight, the camera's name in
          Frigate is read the same way (``fixedMount`` says which: "model",
          "name" or None).
        """

        assert self.client is not None
        device: dict = {}
        with contextlib.suppress(CameraError):
            device = await self.client.device_information()
        model = str(device.get("model") or "")
        reported: dict[str, Any] = {
            "maker": str(device.get("manufacturer") or "")[:40] or None,
            "model": model[:60] or None,
            "node": None,
            "spaces": None,
            "defaults": None,
            "panTilt": None,
            "zoom": None,
            "fixedMount": "model"
            if fixed_mount(model)
            else "name"
            if not _VIGI_MODEL.search(model) and fixed_mount(self.label)
            else None,
        }
        axes: dict[str, Any] = {}

        configuration = None
        with contextlib.suppress(CameraError):
            configuration = await self._ptz_configuration()
        if configuration is not None:
            reported["defaults"] = [
                _local(child.tag).removeprefix("Default")
                for child in configuration
                if _local(child.tag).startswith("Default")
                and _local(child.tag).endswith("Space")
                and (child.text or "").strip()
            ][:MAX_PTZ_SPACES]

        with contextlib.suppress(CameraError):
            root = await self._call("PTZ", PTZ_NS, "GetNodes", "")
            nodes = [e for e in root.iter() if _local(e.tag) == "PTZNode"]
            token = _text(configuration, "NodeToken")
            named = [node for node in nodes if token and node.get("token") == token]
            if named:
                reported["node"] = token[:64]
            # A reply without PTZNode elements is read whole, as before 0.1.71.
            spaces = _spaces(named or nodes or [root])
            reported["spaces"] = spaces[:MAX_PTZ_SPACES]
            usable = {space["space"] for space in spaces if _usable(space)}
            axes["panTilt"] = reported["panTilt"] = bool(usable & _PAN_TILT_SPACES)
            axes["zoom"] = reported["zoom"] = bool(usable & _ZOOM_SPACES)
        if reported["fixedMount"]:
            axes["panTilt"] = False
        return {**axes, "reported": reported}

    def _profile_xml(self) -> str:
        if not self.profile:
            raise CameraError("camera_unsupported", "攝影機沒有可用的媒體設定檔")
        return f"<tptz:ProfileToken>{escape(self.profile)}</tptz:ProfileToken>"

    async def move(self, direction: str, speed: float, seconds: float) -> None:
        pan, tilt, zoom = DIRECTIONS[direction]
        velocity = (
            f'<tt:Zoom xmlns:tt="{SCHEMA_NS}" x="{zoom * speed:.2f}"/>'
            if zoom
            else f'<tt:PanTilt xmlns:tt="{SCHEMA_NS}" x="{pan * speed:.2f}" '
            f'y="{tilt * speed:.2f}"/>'
        )
        await self._call(
            "PTZ",
            PTZ_NS,
            "ContinuousMove",
            f"{self._profile_xml()}<tptz:Velocity>{velocity}</tptz:Velocity>",
        )
        try:
            await asyncio.sleep(seconds)
        finally:
            await self.stop()

    async def stop(self) -> None:
        await self._call(
            "PTZ",
            PTZ_NS,
            "Stop",
            f"{self._profile_xml()}<tptz:PanTilt>true</tptz:PanTilt>"
            "<tptz:Zoom>true</tptz:Zoom>",
        )

    async def goto(self, token: str) -> None:
        await self._call(
            "PTZ",
            PTZ_NS,
            "GotoPreset",
            f"{self._profile_xml()}"
            f"<tptz:PresetToken>{escape(token)}</tptz:PresetToken>",
        )

    async def save_preset(self, name: str, token: str | None) -> str:
        replace = (
            f"<tptz:PresetToken>{escape(token)}</tptz:PresetToken>" if token else ""
        )
        root = await self._call(
            "PTZ",
            PTZ_NS,
            "SetPreset",
            f"{self._profile_xml()}<tptz:PresetName>{escape(name)}</tptz:PresetName>"
            f"{replace}",
        )
        return _text(root, "PresetToken")[:64] or (token or "")

    async def remove_preset(self, token: str) -> None:
        await self._call(
            "PTZ",
            PTZ_NS,
            "RemovePreset",
            f"{self._profile_xml()}"
            f"<tptz:PresetToken>{escape(token)}</tptz:PresetToken>",
        )

    # Image -----------------------------------------------------------------

    def _source_xml(self) -> str:
        if not self.source:
            raise CameraError("camera_unsupported", "攝影機沒有影像來源設定")
        return f"<timg:VideoSourceToken>{escape(self.source)}</timg:VideoSourceToken>"

    async def image(self) -> dict:
        settings = await self._call(
            "Imaging", IMAGING_NS, "GetImagingSettings", self._source_xml()
        )
        options = None
        with contextlib.suppress(CameraError):
            options = await self._call(
                "Imaging", IMAGING_NS, "GetOptions", self._source_xml()
            )
        result: dict[str, Any] = {}
        for key, element in IMAGE_FIELDS:
            value = _number(_text(settings, "ImagingSettings", element))
            if value is None:
                continue
            low = (
                _number(_text(options, element, "Min")) if options is not None else None
            )
            high = (
                _number(_text(options, element, "Max")) if options is not None else None
            )
            result[key] = {
                "value": value,
                "min": 0.0 if low is None else low,
                "max": 100.0 if high is None else high,
            }
        mode = _text(settings, "ImagingSettings", "IrCutFilter").upper()
        if mode in IR_CUT_MODES:
            modes = (
                [
                    (e.text or "").strip().upper()
                    for e in options.iter()
                    if _local(e.tag) == "IrCutFilterModes"
                ]
                if options is not None
                else []
            )
            result["irCut"] = {
                "value": mode,
                "options": [m for m in IR_CUT_MODES if m in modes]
                or list(IR_CUT_MODES),
            }
        return result

    async def set_image(self, changes: dict) -> None:
        parts = []
        for key, element in IMAGE_FIELDS[:3]:
            if key in changes:
                parts.append(f"<tt:{element}>{changes[key]:g}</tt:{element}>")
        if "irCut" in changes:
            parts.append(f"<tt:IrCutFilter>{changes['irCut']}</tt:IrCutFilter>")
        if "sharpness" in changes:
            parts.append(f"<tt:Sharpness>{changes['sharpness']:g}</tt:Sharpness>")
        await self._call(
            "Imaging",
            IMAGING_NS,
            "SetImagingSettings",
            f'{self._source_xml()}<timg:ImagingSettings xmlns:tt="{SCHEMA_NS}">'
            f"{''.join(parts)}</timg:ImagingSettings>"
            "<timg:ForcePersistence>true</timg:ForcePersistence>",
        )

    # Quality (Media v1 video encoders) ----------------------------------------

    async def _encoders(self) -> list[tuple[str, Any]]:
        """(profile token, VideoEncoderConfiguration element) of the first two profiles.

        The camera lists its main stream first, then the sub stream.
        """

        root = await self._call("Media", MEDIA_NS, "GetProfiles", "")
        found = []
        for element in root.iter():
            if _local(element.tag) != "Profiles" or not element.get("token"):
                continue
            encoder = _first_child_path(element, ("VideoEncoderConfiguration",))
            if encoder is not None and encoder.get("token"):
                found.append((element.get("token"), encoder))
            if len(found) == 2:
                break
        return found

    async def quality(self) -> list[dict]:
        streams = []
        for index, (profile, encoder) in enumerate(await self._encoders()):
            codec = _text(encoder, "Encoding").upper()
            stream = {
                "profile": profile[:64],
                "name": ("主串流", "子串流")[index],
                "codec": {"H264": "H.264", "H265": "H.265"}.get(codec, codec)[:16],
                "width": _int(_text(encoder, "Resolution", "Width")),
                "height": _int(_text(encoder, "Resolution", "Height")),
                "fps": _int(_text(encoder, "RateControl", "FrameRateLimit")),
                "bitrate": _int(_text(encoder, "RateControl", "BitrateLimit")),
                "resolutions": [],
                "fpsRange": None,
                "bitrateRange": None,
            }
            with contextlib.suppress(CameraError):
                options = await self._call(
                    "Media",
                    MEDIA_NS,
                    "GetVideoEncoderConfigurationOptions",
                    f"<trt:ConfigurationToken>{escape(encoder.get('token'))}"
                    f"</trt:ConfigurationToken><trt:ProfileToken>{escape(profile)}"
                    "</trt:ProfileToken>",
                )
                # Media v1 only describes H.264 (and JPEG/MPEG4); an H.265
                # stream keeps its own size and the H.264 ranges.
                h264 = _first(options, "Options", "H264")
                if h264 is not None:
                    sizes = [
                        (_int(_text(r, "Width")), _int(_text(r, "Height")))
                        for r in h264
                        if _local(r.tag) == "ResolutionsAvailable"
                    ]
                    stream["resolutions"] = [
                        [w, h] for w, h in dict.fromkeys(sizes) if w and h
                    ][:16]
                    low = _int(_text(h264, "FrameRateRange", "Min"))
                    high = _int(_text(h264, "FrameRateRange", "Max"))
                    if low and high:
                        stream["fpsRange"] = [low, high]
                bitrate = _first(options, "Extension", "H264", "BitrateRange")
                low, high = (
                    _int(_text(bitrate, "Min")),
                    _int(_text(bitrate, "Max")),
                )
                if low is not None and high:
                    stream["bitrateRange"] = [low, high]
            current = [stream["width"], stream["height"]]
            if stream["width"] and current not in stream["resolutions"]:
                stream["resolutions"].insert(0, current)
            streams.append(stream)
        return streams

    async def set_quality(
        self, profile: str, changes: dict
    ) -> tuple[int | None, int | None]:
        """Rewrite one encoder; ONVIF wants the whole configuration back.

        Returns the stream's width and height from before the change.
        """

        encoder = next((e for p, e in await self._encoders() if p == profile), None)
        if encoder is None:
            raise CameraError("camera_unsupported", "找不到這個串流")
        before = (
            _int(_text(encoder, "Resolution", "Width")),
            _int(_text(encoder, "Resolution", "Height")),
        )
        for path, key in (
            (("Resolution", "Width"), "width"),
            (("Resolution", "Height"), "height"),
            (("RateControl", "FrameRateLimit"), "fps"),
            (("RateControl", "BitrateLimit"), "bitrate"),
        ):
            if key in changes:
                field = _first_child_path(encoder, path)
                if field is None:
                    raise CameraError("camera_unsupported", "攝影機不支援調整此項目")
                field.text = str(int(changes[key]))
        children = "".join(tostring(child, encoding="unicode") for child in encoder)
        await self._call(
            "Media",
            MEDIA_NS,
            "SetVideoEncoderConfiguration",
            f'<trt:Configuration token="{escape(encoder.get("token"))}">{children}'
            "</trt:Configuration><trt:ForcePersistence>true</trt:ForcePersistence>",
        )
        return before

    async def stream_uris(self, profiles: list[str]) -> dict[str, str]:
        """RTSP address of each profile, without credentials; failures left out."""

        assert self.client is not None
        media = self.urls.get("Media")
        found: dict[str, str] = {}
        for token in profiles if media else []:
            with contextlib.suppress(CameraError, ValueError):
                uri = await self.client.stream_uri(media, token)
                if uri:
                    found[token] = uri
        return found

    # Clock -----------------------------------------------------------------

    async def clock(self) -> dict:
        assert self.client is not None
        root = await self.client.call(
            self.client.device_url,
            f"{DEVICE_NS}/GetSystemDateAndTime",
            "<tds:GetSystemDateAndTime/>",
        )
        utc = _first(root, "UTCDateTime")
        values = [
            _int(_text(utc, *path))
            for path in (
                ("Date", "Year"),
                ("Date", "Month"),
                ("Date", "Day"),
                ("Time", "Hour"),
                ("Time", "Minute"),
                ("Time", "Second"),
            )
        ]
        camera_time = None
        drift = None
        if all(value is not None for value in values):
            with contextlib.suppress(ValueError, TypeError):
                moment = datetime(*values, tzinfo=UTC)  # type: ignore[arg-type,misc]
                camera_time = moment.isoformat()
                drift = int((moment - datetime.now(UTC)).total_seconds())
        server = None
        with contextlib.suppress(CameraError):
            ntp = await self.client.call(
                self.client.device_url, f"{DEVICE_NS}/GetNTP", "<tds:GetNTP/>"
            )
            server = (
                _text(ntp, "NTPManual", "DNSname")
                or _text(ntp, "NTPManual", "IPv4Address")
                or _text(ntp, "NTPFromDHCP", "DNSname")
                or _text(ntp, "NTPFromDHCP", "IPv4Address")
                or None
            )
        return {
            "ntp": _text(root, "DateTimeType").upper() == "NTP",
            "server": server,
            "timeZone": _text(root, "TimeZone", "TZ")[:40] or None,
            "cameraTime": camera_time,
            "driftSeconds": drift,
        }

    async def set_clock(self, ntp: bool, server: str, time_zone: str | None) -> None:
        assert self.client is not None
        now = datetime.now(UTC)
        zone = f"<tds:TimeZone><tt:TZ>{posix_tz(time_zone, now)}</tt:TZ></tds:TimeZone>"
        if ntp:
            await self.client.call(
                self.client.device_url,
                f"{DEVICE_NS}/SetNTP",
                "<tds:SetNTP><tds:FromDHCP>false</tds:FromDHCP><tds:NTPManual>"
                f"<tt:Type>DNS</tt:Type><tt:DNSname>{escape(server)}</tt:DNSname>"
                "</tds:NTPManual></tds:SetNTP>",
            )
            body = (
                "<tds:SetSystemDateAndTime><tds:DateTimeType>NTP</tds:DateTimeType>"
                f"<tds:DaylightSavings>false</tds:DaylightSavings>{zone}"
                "</tds:SetSystemDateAndTime>"
            )
        else:
            # Manual: the hub's own clock, as on activation.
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
        await self.client.call(
            self.client.device_url, f"{DEVICE_NS}/SetSystemDateAndTime", body
        )

    # Everything at once ----------------------------------------------------

    async def info(self) -> dict:
        """Supported features and current values; a failing section is null."""

        assert self.client is not None
        result: dict[str, Any] = {
            "host": self.access["host"],
            "port": self.client.port,
            "quality": None,
            "ptz": None,
            "image": None,
            "clock": None,
        }
        if "Media" in self.urls:
            with contextlib.suppress(CameraError):
                result["quality"] = await self.quality() or None
        if "PTZ" in self.urls and self.profile:
            ptz: dict[str, Any] = {}
            with contextlib.suppress(CameraError):
                ptz["presets"] = await self.presets()
            axes = await self.ptz_axes()
            # Null when the PTZ service answers neither request, as before.
            if ptz or "panTilt" in axes or "zoom" in axes:
                result["ptz"] = {"presets": [], **ptz, **axes}
        if "Imaging" in self.urls and self.source:
            with contextlib.suppress(CameraError):
                result["image"] = await self.image() or None
        with contextlib.suppress(CameraError):
            result["clock"] = await self.clock()
        return result


def _number(value: str) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 2)

"""Camera configuration: YAML in, validated objects out.

Everything that can be wrong with an install should be wrong *at startup*, in a
message naming the camera and the line. The alternative is a zone with a typo
in its label that simply never fires, discovered six weeks later when a customer
asks why they were not told about the man in their carport.

So this module validates aggressively and refuses to guess: an unknown key is
an error, a zone with two vertices is an error, and a rule that watches for a
label the configured detector cannot emit is an error -- checked in
`build_camera()` where both halves are finally known.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from pipeline.geometry import Polygon, Segment
from pipeline.types import PixelFormat

__all__ = [
    "DetectorConfig",
    "ZoneConfig",
    "LineConfig",
    "ClipConfig",
    "SinkConfig",
    "SourceConfig",
    "TrackerConfig",
    "CameraConfig",
    "SiteConfig",
    "ConfigError",
    "load_site",
]


class ConfigError(ValueError):
    """A configuration that cannot be run, with the reason."""


def _require(mapping: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in mapping:
        raise ConfigError(f"{where}: missing required key {key!r}")
    return mapping[key]


def _reject_unknown(mapping: Mapping[str, Any], known: Sequence[str], where: str) -> None:
    unknown = sorted(set(mapping) - set(known))
    if unknown:
        raise ConfigError(
            f"{where}: unknown key(s) {unknown}; known keys are {sorted(known)}. "
            "A key nobody reads is a setting nobody applied."
        )


def _points(raw: Any, where: str) -> List[Tuple[float, float]]:
    try:
        return [(float(p[0]), float(p[1])) for p in raw]
    except (TypeError, ValueError, IndexError) as exc:
        raise ConfigError(f"{where}: points must be a list of [x, y] pairs ({exc})")


@dataclass(frozen=True)
class DetectorConfig:
    backend: str = "null"
    weights: Optional[str] = None
    device: str = "cpu"
    score_threshold: float = 0.5
    labels: Optional[List[str]] = None
    max_detections: int = 50
    #: Run the detector on one frame in N. On an RK3588 pulling four cameras,
    #: inference is the budget: 10 fps in and detect_every=2 means each camera
    #: costs 5 inferences a second. Tracking still sees every frame's ring
    #: buffer, so clips stay smooth.
    detect_every: int = 1

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "DetectorConfig":
        _reject_unknown(
            raw,
            [f.name for f in DetectorConfig.__dataclass_fields__.values()],
            where,
        )
        cfg = DetectorConfig(**dict(raw))
        if cfg.detect_every < 1:
            raise ConfigError(f"{where}: detect_every must be >= 1")
        if not 0.0 <= cfg.score_threshold <= 1.0:
            raise ConfigError(f"{where}: score_threshold must be in [0, 1]")
        return cfg

    def build_kwargs(self) -> Dict[str, Any]:
        """Kwargs for `models.registry.build_detector`, minus pipeline-only keys."""
        kwargs: Dict[str, Any] = {
            "score_threshold": self.score_threshold,
            "max_detections": self.max_detections,
        }
        if self.labels:
            kwargs["labels"] = list(self.labels)
        if self.backend.startswith("rfdetr-"):
            kwargs["weights"] = self.weights
            kwargs["device"] = self.device
        return kwargs


@dataclass(frozen=True)
class ZoneConfig:
    name: str
    points: List[Tuple[float, float]]
    labels: List[str] = field(default_factory=lambda: ["person"])
    dwell_s: float = 0.0
    cooldown_s: float = 30.0
    min_score: float = 0.0
    emit_enter: bool = True
    emit_exit: bool = False
    record_clip: bool = True

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "ZoneConfig":
        _reject_unknown(
            raw, [f.name for f in ZoneConfig.__dataclass_fields__.values()], where
        )
        data = dict(raw)
        name = _require(data, "name", where)
        data["points"] = _points(_require(data, "points", f"{where}.{name}"), where)
        return ZoneConfig(**data)


@dataclass(frozen=True)
class LineConfig:
    name: str
    points: List[Tuple[float, float]]
    labels: List[str] = field(default_factory=lambda: ["person"])
    direction: str = "any"
    cooldown_s: float = 10.0
    min_score: float = 0.0
    record_clip: bool = True

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "LineConfig":
        _reject_unknown(
            raw, [f.name for f in LineConfig.__dataclass_fields__.values()], where
        )
        data = dict(raw)
        name = _require(data, "name", where)
        pts = _points(_require(data, "points", f"{where}.{name}"), where)
        if len(pts) != 2:
            raise ConfigError(
                f"{where}.{name}: a line needs exactly two points, got {len(pts)}"
            )
        data["points"] = pts
        return LineConfig(**data)


@dataclass(frozen=True)
class ClipConfig:
    directory: str = "/var/lib/veyviz/clips"
    pre_roll_s: float = 5.0
    post_roll_s: float = 8.0
    max_clip_s: float = 60.0
    max_buffer_frames: int = 150
    max_buffer_mb: int = 128
    encoder: str = "libx264"
    enabled: bool = True

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "ClipConfig":
        _reject_unknown(
            raw, [f.name for f in ClipConfig.__dataclass_fields__.values()], where
        )
        cfg = ClipConfig(**dict(raw))
        if cfg.pre_roll_s < 0 or cfg.post_roll_s < 0:
            raise ConfigError(f"{where}: roll durations cannot be negative")
        return cfg


@dataclass(frozen=True)
class SinkConfig:
    #: Local journal. Always on: it is the record that survives a hub outage.
    jsonl_path: Optional[str] = "/var/lib/veyviz/events.jsonl"
    #: Hub endpoint on the LAN. Metadata only -- no frames leave the box.
    hub_url: Optional[str] = None
    hub_token: Optional[str] = None
    hub_timeout_s: float = 2.0

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "SinkConfig":
        _reject_unknown(
            raw, [f.name for f in SinkConfig.__dataclass_fields__.values()], where
        )
        return SinkConfig(**dict(raw))


@dataclass(frozen=True)
class SourceConfig:
    url: str = ""
    width: int = 640
    height: int = 360
    fps: int = 10
    transport: str = "tcp"
    hwaccel: Optional[str] = None
    pixel_format: str = "rgb24"

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "SourceConfig":
        _reject_unknown(
            raw, [f.name for f in SourceConfig.__dataclass_fields__.values()], where
        )
        cfg = SourceConfig(**dict(raw))
        if not cfg.url:
            raise ConfigError(f"{where}: source.url is required")
        PixelFormat(cfg.pixel_format)  # raises on a typo, names the value
        return cfg


@dataclass(frozen=True)
class TrackerConfig:
    iou_threshold: float = 0.25
    min_hits: int = 3
    max_age_s: float = 2.0
    max_tracks: int = 64

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "TrackerConfig":
        _reject_unknown(
            raw, [f.name for f in TrackerConfig.__dataclass_fields__.values()], where
        )
        return TrackerConfig(**dict(raw))


@dataclass(frozen=True)
class CameraConfig:
    camera_id: str
    source: SourceConfig
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    tracker: TrackerConfig = field(default_factory=TrackerConfig)
    zones: List[ZoneConfig] = field(default_factory=list)
    lines: List[LineConfig] = field(default_factory=list)
    clips: ClipConfig = field(default_factory=ClipConfig)

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> "CameraConfig":
        where = f"camera {raw.get('camera_id', '?')!r}"
        _reject_unknown(
            raw, [f.name for f in CameraConfig.__dataclass_fields__.values()], where
        )
        camera_id = _require(raw, "camera_id", where)
        cfg = CameraConfig(
            camera_id=camera_id,
            source=SourceConfig.from_dict(_require(raw, "source", where), where),
            detector=DetectorConfig.from_dict(raw.get("detector", {}), where),
            tracker=TrackerConfig.from_dict(raw.get("tracker", {}), where),
            zones=[
                ZoneConfig.from_dict(z, f"{where}.zones") for z in raw.get("zones", [])
            ],
            lines=[
                LineConfig.from_dict(l, f"{where}.lines") for l in raw.get("lines", [])
            ],
            clips=ClipConfig.from_dict(raw.get("clips", {}), where),
        )
        if not cfg.zones and not cfg.lines:
            raise ConfigError(
                f"{where}: no zones and no lines. A camera with no rule detects "
                "and forgets; if that is genuinely wanted, say so with a zone "
                "covering the frame."
            )
        cfg.validate_geometry()
        return cfg

    def validate_geometry(self) -> None:
        """Every vertex must be inside the frame the source will actually emit.

        A zone drawn on a 1920x1080 snapshot and pasted into a config whose
        source scales to 640x360 is the single most common install mistake, and
        its symptom -- a rule that never fires -- looks exactly like a camera
        fault.
        """
        w, h = self.source.width, self.source.height
        for shape, kind in (
            [(z, "zone") for z in self.zones] + [(l, "line") for l in self.lines]
        ):
            for (x, y) in shape.points:
                if not (0 <= x <= w and 0 <= y <= h):
                    raise ConfigError(
                        f"camera {self.camera_id!r}: {kind} {shape.name!r} has a "
                        f"vertex at ({x:g}, {y:g}) outside the {w}x{h} frame this "
                        "source produces. Zones are in the *scaled* frame's "
                        "pixels, not the camera's native resolution."
                    )

    def polygons(self) -> List[Polygon]:
        return [Polygon(z.name, z.points) for z in self.zones]

    def segments(self) -> List[Segment]:
        return [Segment(l.name, l.points[0], l.points[1]) for l in self.lines]


@dataclass(frozen=True)
class SiteConfig:
    cameras: List[CameraConfig]
    sinks: SinkConfig = field(default_factory=SinkConfig)

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> "SiteConfig":
        _reject_unknown(raw, ["cameras", "sinks"], "site")
        cameras = [CameraConfig.from_dict(c) for c in _require(raw, "cameras", "site")]
        if not cameras:
            raise ConfigError("site: no cameras configured")
        ids = [c.camera_id for c in cameras]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ConfigError(f"site: duplicate camera_id(s) {dupes}")
        return SiteConfig(
            cameras=cameras,
            sinks=SinkConfig.from_dict(raw.get("sinks", {}), "site.sinks"),
        )


def load_site(path: str) -> SiteConfig:
    """Read and validate a site YAML file."""
    import yaml  # deferred: keeps `import pipeline.config` free of PyYAML

    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    return SiteConfig.from_dict(raw)

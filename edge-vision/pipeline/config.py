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
    "ShapeConfig",
    "TillConfig",
    "RetailConfig",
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
class ShapeConfig:
    """A named polygon or segment that a retail rule watches.

    Retail shapes carry their own points rather than naming an entry under
    `zones:` / `lines:`, because those entries *also* build a `ZoneRule` or a
    `LineRule`. A footfall line that pointed at an existing `lines:` entry
    would report every crossing twice, once as an ordinary line event and once
    as a footfall crossing, and the second count would quietly become the
    shop's daily figure.
    """

    name: str
    points: List[Tuple[float, float]]
    labels: Optional[List[str]] = None
    #: Shelf gaps only: what counts as something standing in front of the gap.
    occluder_labels: Optional[List[str]] = None

    @staticmethod
    def from_dict(
        raw: Mapping[str, Any], where: str, *, vertices: Optional[int] = None
    ) -> "ShapeConfig":
        _reject_unknown(
            raw, [f.name for f in ShapeConfig.__dataclass_fields__.values()], where
        )
        data = dict(raw)
        name = _require(data, "name", where)
        pts = _points(_require(data, "points", f"{where}.{name}"), where)
        if vertices is not None and len(pts) != vertices:
            raise ConfigError(
                f"{where}.{name}: needs exactly {vertices} points, got {len(pts)}"
            )
        if vertices is None and len(pts) < 3:
            raise ConfigError(
                f"{where}.{name}: a zone needs at least three points, got {len(pts)}"
            )
        data["points"] = pts
        return ShapeConfig(**data)


@dataclass(frozen=True)
class TillConfig:
    """One till lane on this camera: the scan line and its correlator.

    `till_id` is not optional and is not derived from the camera id. A camera
    may cover two lanes and a lane may be watched by two cameras; correlating a
    lane's item passes against the neighbour's baskets is the one arithmetic
    error in this feature that produces confident, plausible, entirely
    fictitious accusations against a named person.
    """

    till_id: str
    #: The scan line, exactly two points, in the scaled frame's pixels.
    points: List[Tuple[float, float]]
    labels: List[str] = field(default_factory=lambda: ["item"])
    direction: str = "forward"
    min_score: float = 0.0
    lockout_s: float = 0.8
    gap_taint_s: float = 3.0
    #: The retrospective buffer. `clips.enabled` still decides whether any of
    #: this camera's footage is written at all.
    clip_buffer_frames: int = 1200
    clip_buffer_mb: int = 192

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "TillConfig":
        _reject_unknown(
            raw, [f.name for f in TillConfig.__dataclass_fields__.values()], where
        )
        data = dict(raw)
        till_id = _require(data, "till_id", where)
        pts = _points(_require(data, "points", f"{where}.{till_id}"), where)
        if len(pts) != 2:
            raise ConfigError(
                f"{where}.{till_id}: a scan line needs exactly two points, "
                f"got {len(pts)}"
            )
        data["points"] = pts
        cfg = TillConfig(**data)
        if cfg.direction not in ("forward", "reverse"):
            raise ConfigError(
                f"{where}.{till_id}: direction must be 'forward' or 'reverse', "
                f"got {cfg.direction!r}. 'any' would count an item the cashier "
                "pulled back towards themselves as a second item."
            )
        return cfg

    @property
    def name(self) -> str:
        return f"scan.{self.till_id}"


@dataclass(frozen=True)
class RetailConfig:
    """Which of the retail rules this camera runs, and on what geometry.

    Every section is optional and absent means the rule is not built. The
    thresholds are *not* here: they live in the site's tuning file, which is
    versioned, fingerprinted and refused at load if its behaviour changed
    without being re-stamped. Splitting them is deliberate — geometry is an
    install-time fact about where the camera points, and a threshold is an
    operational decision somebody has to sign for.
    """

    footfall: Optional[ShapeConfig] = None
    queue: Optional[ShapeConfig] = None
    shelf: Optional[ShapeConfig] = None
    ppe: Optional[ShapeConfig] = None
    after_hours: Optional[ShapeConfig] = None
    attendance: Optional[ShapeConfig] = None

    #: Sections whose geometry is a line rather than a polygon.
    LINE_SECTIONS = ("footfall", "attendance")

    @staticmethod
    def from_dict(raw: Mapping[str, Any], where: str) -> "RetailConfig":
        known = [f.name for f in RetailConfig.__dataclass_fields__.values()]
        _reject_unknown(raw, known, where)
        built: Dict[str, ShapeConfig] = {}
        for section, value in raw.items():
            vertices = 2 if section in RetailConfig.LINE_SECTIONS else None
            built[section] = ShapeConfig.from_dict(
                value, f"{where}.{section}", vertices=vertices
            )
        return RetailConfig(**built)

    def shapes(self) -> List[Tuple[str, ShapeConfig]]:
        return [
            (f.name, getattr(self, f.name))
            for f in RetailConfig.__dataclass_fields__.values()
            if getattr(self, f.name) is not None
        ]


@dataclass(frozen=True)
class CameraConfig:
    camera_id: str
    source: SourceConfig
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    tracker: TrackerConfig = field(default_factory=TrackerConfig)
    zones: List[ZoneConfig] = field(default_factory=list)
    lines: List[LineConfig] = field(default_factory=list)
    clips: ClipConfig = field(default_factory=ClipConfig)
    #: The till lane, if this camera watches one.
    till: Optional[TillConfig] = None
    retail: RetailConfig = field(default_factory=RetailConfig)

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> "CameraConfig":
        where = f"camera {raw.get('camera_id', '?')!r}"
        _reject_unknown(
            raw, [f.name for f in CameraConfig.__dataclass_fields__.values()], where
        )
        camera_id = _require(raw, "camera_id", where)
        till_raw = raw.get("till")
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
            till=(
                None if till_raw is None else TillConfig.from_dict(till_raw, f"{where}.till")
            ),
            retail=RetailConfig.from_dict(raw.get("retail", {}), f"{where}.retail"),
        )
        if not cfg.zones and not cfg.lines and cfg.till is None and not cfg.retail.shapes():
            raise ConfigError(
                f"{where}: no zones, no lines, no till and no retail rules. A "
                "camera with no rule detects and forgets; if that is genuinely "
                "wanted, say so with a zone covering the frame."
            )
        cfg.validate_geometry()
        return cfg

    def validate_geometry(self) -> None:
        """Every vertex must be inside the frame the source will actually emit.

        A zone drawn on a 1920x1080 snapshot and pasted into a config whose
        source scales to 640x360 is the single most common install mistake, and
        its symptom -- a rule that never fires -- looks exactly like a camera
        fault. The till's scan line and the retail shapes are checked the same
        way and for the same reason: a scan line outside the frame counts no
        items, and a till that counts no items reads as a shop with nothing
        wrong in it.
        """
        w, h = self.source.width, self.source.height
        shapes: List[Tuple[Any, str]] = (
            [(z, "zone") for z in self.zones] + [(l, "line") for l in self.lines]
        )
        if self.till is not None:
            shapes.append((self.till, "scan line"))
        shapes.extend((shape, f"retail {section}") for section, shape in self.retail.shapes())
        for shape, kind in shapes:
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
    #: The site this box belongs to. Stamped onto every non-scan incident, so
    #: a report can be traced to a shop rather than to a camera nobody can place.
    site_id: str = "unconfigured-site"
    #: Path to the versioned tuning file. `build_site` loads it; a camera with
    #: a till or a retail rule and no tuning file runs on the shipped defaults,
    #: which put the site in advisory mode and name nobody.
    tuning_path: Optional[str] = None

    @staticmethod
    def from_dict(raw: Mapping[str, Any]) -> "SiteConfig":
        _reject_unknown(raw, ["cameras", "sinks", "site_id", "tuning_path"], "site")
        cameras = [CameraConfig.from_dict(c) for c in _require(raw, "cameras", "site")]
        if not cameras:
            raise ConfigError("site: no cameras configured")
        ids = [c.camera_id for c in cameras]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ConfigError(f"site: duplicate camera_id(s) {dupes}")
        tills = [c.till.till_id for c in cameras if c.till is not None]
        till_dupes = sorted({t for t in tills if tills.count(t) > 1})
        if till_dupes:
            raise ConfigError(
                f"site: till_id(s) {till_dupes} appear on more than one camera. "
                "Two correlators for one till each see half the items and both "
                "report the other half as unscanned."
            )
        return SiteConfig(
            cameras=cameras,
            sinks=SinkConfig.from_dict(raw.get("sinks", {}), "site.sinks"),
            site_id=raw.get("site_id", "unconfigured-site"),
            tuning_path=raw.get("tuning_path"),
        )


def load_site(path: str) -> SiteConfig:
    """Read and validate a site YAML file."""
    import yaml  # deferred: keeps `import pipeline.config` free of PyYAML

    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    return SiteConfig.from_dict(raw)

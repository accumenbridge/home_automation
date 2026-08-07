"""Config objects -> running pipeline objects.

Kept apart from `config.py` (which must stay importable with nothing
installed) and from `pipeline.py` (which must not know that YAML exists). This
is the only module that knows about all three of configuration, models and
sinks, and it is deliberately the shortest one.
"""

from __future__ import annotations

import os
from typing import List, Optional, Tuple

from models.registry import build_detector
from pipeline.clips import ClipRecorder, FfmpegClipWriter
from pipeline.clock import Clock, SystemClock
from pipeline.config import (
    CameraConfig,
    ClipConfig,
    ShapeConfig,
    SinkConfig,
    SiteConfig,
)
from pipeline.events import EventSink, FanOutSink, HttpSink, JsonlSink, MemorySink
from pipeline.geometry import Polygon, Segment
from pipeline.pipeline import CameraPipeline
from pipeline.rules import (
    AfterHoursRule,
    AttendanceRule,
    FootfallRule,
    IdentityMatcher,
    LineRule,
    NonScanCorrelator,
    PpeRule,
    QueueRule,
    RetroClipper,
    Rule,
    ScanLineRule,
    ShelfGapRule,
    SiteTuning,
    TuningStore,
    ZoneRule,
)
from pipeline.source import FrameSource, RtspSource
from pipeline.till import TillLane
from pipeline.tracker import IoUTracker
from pipeline.types import PixelFormat

__all__ = [
    "build_rules",
    "build_recorder",
    "build_sink",
    "build_camera",
    "build_site",
    "build_till",
    "load_tuning",
]


def _polygon(shape: ShapeConfig) -> Polygon:
    return Polygon(shape.name, shape.points)


def _segment(shape: ShapeConfig) -> Segment:
    return Segment(shape.name, shape.points[0], shape.points[1])


def build_rules(
    config: CameraConfig,
    *,
    tuning: Optional[SiteTuning] = None,
    matcher: Optional[IdentityMatcher] = None,
) -> List[Rule]:
    """Every rule this camera runs, general and retail, from configuration.

    ``tuning`` carries the thresholds. Omitting it is legitimate and is what a
    freshly commissioned site gets: `SiteTuning`'s defaults put the site in
    advisory mode with `attribute_to_cashier` off, so a box that ran before
    anyone tuned it produces a real feed and names nobody.
    """
    site_tuning = tuning if tuning is not None else SiteTuning(site_id="unconfigured-site")
    rules: List[Rule] = []
    for zone, polygon in zip(config.zones, config.polygons()):
        rules.append(
            ZoneRule(
                f"{config.camera_id}.{zone.name}",
                polygon,
                labels=zone.labels,
                dwell_s=zone.dwell_s,
                cooldown_s=zone.cooldown_s,
                min_score=zone.min_score,
                emit_enter=zone.emit_enter,
                emit_exit=zone.emit_exit,
                record_clip=zone.record_clip,
            )
        )
    for line, segment in zip(config.lines, config.segments()):
        rules.append(
            LineRule(
                f"{config.camera_id}.{line.name}",
                segment,
                labels=line.labels,
                direction=line.direction,
                cooldown_s=line.cooldown_s,
                min_score=line.min_score,
                record_clip=line.record_clip,
            )
        )
    rules.extend(build_retail_rules(config, site_tuning, matcher=matcher))
    if config.till is not None:
        rules.append(build_scan_line(config, site_tuning))
    return rules


def build_retail_rules(
    config: CameraConfig,
    tuning: SiteTuning,
    *,
    matcher: Optional[IdentityMatcher] = None,
) -> List[Rule]:
    """The retail rules named in `camera.retail:`, in a fixed order."""
    retail = config.retail
    rules: List[Rule] = []
    cam = config.camera_id

    def rule_id(section: str, shape: ShapeConfig) -> str:
        return f"{cam}.{section}.{shape.name}"

    if retail.footfall is not None:
        rules.append(
            FootfallRule(
                rule_id("footfall", retail.footfall),
                _segment(retail.footfall),
                tuning.footfall,
                labels=retail.footfall.labels or ("person",),
            )
        )
    if retail.queue is not None:
        rules.append(
            QueueRule(
                rule_id("queue", retail.queue),
                _polygon(retail.queue),
                tuning.queue,
                labels=retail.queue.labels or ("person",),
            )
        )
    if retail.shelf is not None:
        rules.append(
            ShelfGapRule(
                rule_id("shelf", retail.shelf),
                _polygon(retail.shelf),
                tuning.shelf,
                labels=retail.shelf.labels or ("shelf_gap",),
                occluder_labels=retail.shelf.occluder_labels or ("person",),
            )
        )
    if retail.ppe is not None:
        rules.append(
            PpeRule(
                rule_id("ppe", retail.ppe),
                _polygon(retail.ppe),
                tuning.ppe,
                labels=retail.ppe.labels or ("person",),
                frame_size=(config.source.width, config.source.height),
            )
        )
    if retail.after_hours is not None:
        rules.append(
            AfterHoursRule(
                rule_id("after_hours", retail.after_hours),
                _polygon(retail.after_hours),
                tuning.after_hours,
                labels=retail.after_hours.labels or ("person",),
            )
        )
    if retail.attendance is not None:
        rules.append(
            AttendanceRule(
                rule_id("attendance", retail.attendance),
                _segment(retail.attendance),
                tuning.attendance,
                matcher=matcher,
                labels=retail.attendance.labels or ("person",),
            )
        )
    return rules


def build_scan_line(config: CameraConfig, tuning: SiteTuning) -> ScanLineRule:
    till = config.till
    assert till is not None  # callers check; keeps the type checker honest
    return ScanLineRule(
        f"{config.camera_id}.{till.name}",
        _segment(ShapeConfig(name=till.name, points=till.points)),
        till_id=till.till_id,
        labels=till.labels,
        direction=till.direction,
        min_score=till.min_score,
        lockout_s=till.lockout_s,
        gap_taint_s=till.gap_taint_s,
    )


def build_till(
    config: CameraConfig,
    rules: List[Rule],
    *,
    site_id: str,
    tuning: SiteTuning,
    tuning_fingerprint: str = "",
    clipper: Optional[RetroClipper] = None,
) -> Optional[TillLane]:
    """Join this camera's scan line to its correlator.

    ``rules`` is the list `build_rules` produced, so the lane drains the *same*
    `ScanLineRule` object the pipeline evaluates. Building a second one here
    would give the correlator an object that never sees a frame, and the till
    would report every basket as clean forever.
    """
    if config.till is None:
        return None
    scan = next(
        (
            r
            for r in rules
            if isinstance(r, ScanLineRule) and r.till_id == config.till.till_id
        ),
        None,
    )
    if scan is None:  # pragma: no cover - build_rules always appends it
        raise ValueError(
            f"camera {config.camera_id!r} declares till "
            f"{config.till.till_id!r} but no scan line rule was built for it"
        )
    if clipper is None and config.clips.enabled:
        clipper = RetroClipper(
            FfmpegClipWriter(
                os.path.join(config.clips.directory, config.camera_id),
                fps=config.source.fps,
                encoder=config.clips.encoder,
            ),
            buffer_s=tuning.non_scan.clip_buffer_s,
            max_frames=config.till.clip_buffer_frames,
            max_bytes=config.till.clip_buffer_mb * 1024 * 1024,
        )
    correlator = NonScanCorrelator(
        site_id=site_id,
        till_id=config.till.till_id,
        camera_id=config.camera_id,
        tuning=tuning.non_scan,
        tuning_revision=tuning.revision,
        tuning_fingerprint=tuning_fingerprint or tuning.fingerprint,
        clipper=clipper,
    )
    return TillLane(scan, correlator, clipper=clipper)


def load_tuning(site: SiteConfig) -> SiteTuning:
    """This site's tuning, or the shipped defaults if none is configured.

    The defaults are not a placeholder: advisory on, attribution off, which is
    the correct behaviour for a site nobody has reviewed the feed of yet.
    """
    if not site.tuning_path:
        return SiteTuning(site_id=site.site_id)
    store = TuningStore.load(site.tuning_path)
    return store.get(site.site_id)


def build_recorder(config: ClipConfig, camera_id: str) -> Optional[ClipRecorder]:
    if not config.enabled:
        return None
    writer = FfmpegClipWriter(
        os.path.join(config.directory, camera_id), encoder=config.encoder
    )
    return ClipRecorder(
        writer,
        pre_roll_s=config.pre_roll_s,
        post_roll_s=config.post_roll_s,
        max_clip_s=config.max_clip_s,
        max_frames=config.max_buffer_frames,
        max_bytes=config.max_buffer_mb * 1024 * 1024,
    )


def build_sink(config: SinkConfig) -> EventSink:
    """Journal first, hub second.

    Order matters: the local journal is written before the network is
    attempted, so an event survives a hub that is down, a LAN that is down, and
    a box that loses power one second later.
    """
    sinks: List[EventSink] = []
    if config.jsonl_path:
        sinks.append(JsonlSink(config.jsonl_path))
    if config.hub_url:
        sinks.append(
            HttpSink(
                config.hub_url, token=config.hub_token, timeout=config.hub_timeout_s
            )
        )
    if not sinks:
        return MemorySink()
    return FanOutSink(*sinks)


def build_camera(
    config: CameraConfig,
    sink: EventSink,
    *,
    clock: Optional[Clock] = None,
    source: Optional[FrameSource] = None,
    site_id: str = "unconfigured-site",
    tuning: Optional[SiteTuning] = None,
    matcher: Optional[IdentityMatcher] = None,
) -> Tuple[CameraPipeline, FrameSource]:
    """One camera, ready to run. ``source`` is injectable for replay and tests.

    The till lane, if this camera has one, is attached to the pipeline as an
    observer and is reachable afterwards as ``pipeline.till``. It has to be the
    same object in both places: the pipeline evaluates the scan line, the lane
    drains it, and a lane holding a second scan line that never sees a frame
    would report every basket in the shop as clean.
    """
    clock = clock or SystemClock()
    site_tuning = tuning if tuning is not None else SiteTuning(site_id=site_id)
    detector = build_detector(config.detector.backend, **config.detector.build_kwargs())
    rules = build_rules(config, tuning=site_tuning, matcher=matcher)
    lane = build_till(config, rules, site_id=site_id, tuning=site_tuning)
    pipeline = CameraPipeline(
        config.camera_id,
        detector=detector,
        rules=rules,
        sink=sink,
        recorder=build_recorder(config.clips, config.camera_id),
        tracker=IoUTracker(
            iou_threshold=config.tracker.iou_threshold,
            min_hits=config.tracker.min_hits,
            max_age_s=config.tracker.max_age_s,
            max_tracks=config.tracker.max_tracks,
        ),
        clock=clock,
        detect_every=config.detector.detect_every,
        observers=() if lane is None else (lane,),
    )
    pipeline.till = lane
    if source is None:
        source = RtspSource(
            config.camera_id,
            config.source.url,
            width=config.source.width,
            height=config.source.height,
            fps=config.source.fps,
            transport=config.source.transport,
            hwaccel=config.source.hwaccel,
            pixel_format=PixelFormat(config.source.pixel_format),
            clock=clock,
        )
    return pipeline, source


def build_site(
    site: SiteConfig,
    *,
    clock: Optional[Clock] = None,
    matcher: Optional[IdentityMatcher] = None,
) -> List[Tuple[CameraPipeline, FrameSource]]:
    sink = build_sink(site.sinks)
    tuning = load_tuning(site)
    return [
        build_camera(
            cam,
            sink,
            clock=clock,
            site_id=site.site_id,
            tuning=tuning,
            matcher=matcher,
        )
        for cam in site.cameras
    ]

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
from pipeline.config import CameraConfig, ClipConfig, SinkConfig, SiteConfig
from pipeline.events import EventSink, FanOutSink, HttpSink, JsonlSink, MemorySink
from pipeline.pipeline import CameraPipeline
from pipeline.rules import LineRule, Rule, ZoneRule
from pipeline.source import FrameSource, RtspSource
from pipeline.tracker import IoUTracker
from pipeline.types import PixelFormat

__all__ = ["build_rules", "build_recorder", "build_sink", "build_camera", "build_site"]


def build_rules(config: CameraConfig) -> List[Rule]:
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
    return rules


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
) -> Tuple[CameraPipeline, FrameSource]:
    """One camera, ready to run. ``source`` is injectable for replay and tests."""
    clock = clock or SystemClock()
    detector = build_detector(config.detector.backend, **config.detector.build_kwargs())
    pipeline = CameraPipeline(
        config.camera_id,
        detector=detector,
        rules=build_rules(config),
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
    )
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
    site: SiteConfig, *, clock: Optional[Clock] = None
) -> List[Tuple[CameraPipeline, FrameSource]]:
    sink = build_sink(site.sinks)
    return [build_camera(cam, sink, clock=clock) for cam in site.cameras]

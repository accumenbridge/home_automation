"""The detector interface, and the licence rule it carries.

Everything above this file -- tracker, rules, clips, events -- is written
against `Detector` and nothing else. That is the whole point: the model is the
part of an edge-vision stack most likely to be replaced (a better model ships,
an NPU runtime changes, a customer's box turns out to be slower than promised),
and it is also the part that cannot run in CI. Both problems have the same fix,
which is to make the model a plug.

**The licence field is not documentation.** `DetectorSpec.licence` is an SPDX
expression and `Detector` implementations are refused at construction time if
that expression is copyleft-network (AGPL). Veyviz ships commercially on a box
at a customer's house; an AGPL model wrapper in the inference path means either
open-sourcing this entire repository or buying an enterprise licence, and that
decision must not be made accidentally by an import. `tests/test_licence.py`
audits the installed environment and the declared dependencies; this class
audits the object actually loaded at runtime, because a wheel vendored onto an
RK3588 by hand never passes through pip.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Sequence, runtime_checkable

from pipeline.licensing import is_network_copyleft
from pipeline.types import Detection, Frame, PixelFormat

__all__ = [
    "DetectorSpec",
    "Detector",
    "BaseDetector",
    "DetectorUnavailable",
    "LicenceRefused",
    "is_network_copyleft",
]


class DetectorUnavailable(RuntimeError):
    """The backend cannot run here: no weights, no runtime, no device.

    Raised at load time with a message that names the missing thing and how to
    get it. Never raised from `detect()` -- a pipeline that has started must
    fail loudly at startup, not silently stop detecting at 3 a.m.
    """


class LicenceRefused(RuntimeError):
    """A detector declared a licence Veyviz cannot ship."""


#: One matcher for the whole repository. `pipeline/licensing.py` owns it
#: because that is where the dependency audit lives; a second copy here would
#: be a second definition of "AGPL", and the day they disagreed the runtime
#: check would pass something the build gate had already rejected.
#: ``AGPL-3.0-only``, ``AGPL-3.0-or-later``, ``GPL-3.0 OR AGPL-3.0`` and the
#: free-text ``GNU Affero General Public License v3`` are all caught;
#: ``GPL-3.0-only``, ``LGPL-3.0`` and ``Apache-2.0`` are not.


@dataclass(frozen=True)
class DetectorSpec:
    """What a detector is, in the terms the rest of the system needs.

    Carried on the instance rather than looked up in a table so that a detector
    loaded from a path nobody anticipated still answers for itself.
    """

    #: Short stable id used in config files and in event payloads, e.g.
    #: "rfdetr-base", "scripted".
    name: str
    #: SPDX expression for the *model weights and the wrapper code combined*.
    #: If the weights and the code differ, state both: "Apache-2.0 AND MIT".
    licence: str
    #: Labels this detector can ever emit. Rules are validated against it at
    #: config load, so a zone rule watching for "persson" fails at startup
    #: rather than never firing.
    labels: Sequence[str]
    #: The resolution the backend runs at. Informational: `detect()` returns
    #: boxes in *frame* pixels regardless.
    input_size: tuple = (640, 640)
    #: Pixel formats `detect()` accepts. A frame in any other format is a
    #: programming error and is refused, not silently converted.
    accepts: Sequence[PixelFormat] = (PixelFormat.RGB24,)
    #: "cpu", "cuda", "rknn", "fake" -- reported in health output so a box that
    #: silently fell back to CPU is visible before the customer notices.
    device: str = "cpu"
    weights: Optional[str] = None
    #: Free-form, e.g. {"weights_sha256": "...", "quantisation": "int8"}.
    meta: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("a detector spec needs a name")
        if not self.licence:
            raise ValueError(
                f"detector {self.name!r} declares no licence; "
                "an unstated licence is a licence nobody checked"
            )
        if is_network_copyleft(self.licence):
            raise LicenceRefused(
                f"detector {self.name!r} declares {self.licence!r}. Veyviz ships "
                "commercially on customer hardware: AGPL in the inference path "
                "means open-sourcing this entire stack or buying an enterprise "
                "licence. Use RF-DETR (Apache-2.0) instead."
            )
        if not self.labels:
            raise ValueError(f"detector {self.name!r} declares no labels")


@runtime_checkable
class Detector(Protocol):
    """What every model backend must provide. This is the whole contract.

    Implementations live in `models/`. Three exist today: `ScriptedDetector`
    (deterministic, no dependencies, what CI runs), `RFDetrDetector`
    (Apache-2.0, the production path) and `NullDetector`.

    Threading: a detector is used from one thread. The pipeline never calls
    `detect()` concurrently on the same instance.
    """

    @property
    def spec(self) -> DetectorSpec:
        """Static description. Cheap, constant, safe to call before `load()`."""

    def load(self) -> None:
        """Acquire weights and runtime. Idempotent.

        Raises `DetectorUnavailable` if the backend cannot run here. The
        pipeline calls this at startup so that a missing model file is a
        failure to start, not a camera that reports nothing.
        """

    def detect(self, frame: Frame) -> List[Detection]:
        """Boxes for one frame, in that frame's pixel coordinates.

        Must not mutate `frame`, must not block on the network, and must return
        `[]` rather than raise when a frame simply contains nothing.
        """

    def close(self) -> None:
        """Release the runtime. Idempotent; safe after a failed `load()`."""


class BaseDetector(ABC):
    """Optional convenience base: score threshold, label filter, load-once.

    A backend may implement `Detector` directly -- the pipeline only checks the
    protocol -- but everything here is the boring part every backend otherwise
    reimplements slightly differently.

    Subclasses implement `_raw_detect()` and, if they need one, `_load()`.
    """

    def __init__(
        self,
        spec: DetectorSpec,
        *,
        score_threshold: float = 0.4,
        labels: Optional[Sequence[str]] = None,
        max_detections: int = 50,
    ):
        if not 0.0 <= score_threshold <= 1.0:
            raise ValueError(f"score_threshold out of range: {score_threshold}")
        self._spec = spec
        self.score_threshold = float(score_threshold)
        self.max_detections = int(max_detections)
        unknown = set(labels or ()) - set(spec.labels)
        if unknown:
            raise ValueError(
                f"detector {spec.name!r} cannot emit {sorted(unknown)}; "
                f"it knows {sorted(spec.labels)}"
            )
        self.labels = tuple(labels) if labels else tuple(spec.labels)
        self._loaded = False

    @property
    def spec(self) -> DetectorSpec:
        return self._spec

    @property
    def loaded(self) -> bool:
        return self._loaded

    def load(self) -> None:
        if self._loaded:
            return
        self._load()
        self._loaded = True

    def _load(self) -> None:  # pragma: no cover - trivial default
        """Backends with a runtime to acquire override this."""

    def detect(self, frame: Frame) -> List[Detection]:
        if not self._loaded:
            raise DetectorUnavailable(
                f"detector {self._spec.name!r} used before load(); the pipeline "
                "calls load() at startup so a missing model fails the boot, not "
                "the burglary"
            )
        if frame.pixel_format not in self._spec.accepts:
            raise ValueError(
                f"detector {self._spec.name!r} accepts "
                f"{[f.value for f in self._spec.accepts]}, "
                f"got {frame.pixel_format.value} from camera {frame.camera_id!r}"
            )
        out: List[Detection] = []
        for det in self._raw_detect(frame):
            if det.score < self.score_threshold:
                continue
            if det.label not in self.labels:
                continue
            box = det.box.clip_to(frame.width, frame.height)
            if box.area <= 0:
                continue
            out.append(
                Detection(
                    label=det.label, score=det.score, box=box, class_id=det.class_id
                )
            )
        out.sort(key=lambda d: d.score, reverse=True)
        return out[: self.max_detections]

    @abstractmethod
    def _raw_detect(self, frame: Frame) -> Sequence[Detection]:
        """Unfiltered detections. Boxes already in frame pixels."""

    def close(self) -> None:
        self._loaded = False

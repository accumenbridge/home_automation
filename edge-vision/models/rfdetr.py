"""RF-DETR: the production detector. Apache-2.0, weights included.

**Why this model and not the obvious one.** The YOLO line most people reach for
(Ultralytics YOLOv8/v11/v12, and the YOLO26 release) is AGPL-3.0. AGPL is not a
detail to be settled later: Veyviz runs this inference on a box installed at a
paying customer's house, which is distribution, and AGPL-3.0 section 13 then
reaches the whole work it is combined with. The two honest options at that
point are open-sourcing this repository or buying Ultralytics' enterprise
licence per deployment. RF-DETR (Roboflow) is Apache-2.0 for both code and the
base checkpoints, so neither question arises. `tests/test_licence.py` is the
gate that keeps someone from undoing this with one `pip install` in a hurry.

**This module imports nothing at module scope.** `rfdetr`, `torch` and the
RKNN runtime are optional: CI has none of them, and neither does a laptop. The
import happens inside `_load()`, so this file is always importable, always
type-checkable, and the failure when the runtime is missing is one clear
`DetectorUnavailable` naming what to install -- not an ImportError at the top
of a module somebody imported for an unrelated reason.

**Weights are not downloaded here.** On the RK3588 the checkpoint is baked into
the image or lives on the `vision-models` volume (see the commented
`edge-vision` service in `docker-compose.yml`). `_load()` refuses to reach the
network: a box that silently pulls 100 MB over a customer's connection on every
restart is a support call, and a box that pulls a *different* checkpoint than
the one that was validated is worse.
"""

from __future__ import annotations

import os
from typing import Any, List, Optional, Sequence

from models.base import BaseDetector, DetectorSpec, DetectorUnavailable
from pipeline.types import BBox, Detection, Frame, PixelFormat

__all__ = ["RFDetrDetector", "RFDETR_LABELS", "RFDETR_VARIANTS"]

#: The COCO classes Veyviz acts on. RF-DETR emits the full 80; everything not
#: in this map is dropped at the boundary rather than carried through the
#: tracker so that a rule can never be written against "toaster".
RFDETR_LABELS = {
    1: "person",
    2: "bicycle",
    3: "car",
    4: "motorcycle",
    6: "bus",
    8: "truck",
    17: "cat",
    18: "dog",
}

#: variant -> (class name in the rfdetr package, input resolution)
RFDETR_VARIANTS = {
    "nano": ("RFDETRNano", 384),
    "small": ("RFDETRSmall", 512),
    "base": ("RFDETRBase", 560),
    "medium": ("RFDETRMedium", 576),
    "large": ("RFDETRLarge", 560),
}


class RFDetrDetector(BaseDetector):
    """Adapter from the `rfdetr` package to Veyviz's `Detector` protocol.

    Parameters
    ----------
    variant:
        One of `RFDETR_VARIANTS`. On an RK3588 with no CUDA, "nano" or "small"
        is the realistic choice; "base" and above assume a discrete GPU.
    weights:
        Path to a local checkpoint. Required. `None` would mean "download",
        and this class does not download.
    device:
        "cpu", "cuda", or "rknn" for the RK3588 NPU via a converted model.
    """

    def __init__(
        self,
        *,
        variant: str = "nano",
        weights: Optional[str] = None,
        device: str = "cpu",
        score_threshold: float = 0.5,
        labels: Optional[Sequence[str]] = None,
        max_detections: int = 50,
    ):
        if variant not in RFDETR_VARIANTS:
            raise ValueError(
                f"unknown RF-DETR variant {variant!r}; "
                f"known: {sorted(RFDETR_VARIANTS)}"
            )
        class_name, resolution = RFDETR_VARIANTS[variant]
        spec = DetectorSpec(
            name=f"rfdetr-{variant}",
            # Both halves stated: the wrapper package and the base checkpoints
            # are Apache-2.0. A fine-tuned checkpoint trained on a customer's
            # own footage inherits whatever that data allows -- if that ever
            # differs, this string is the place it must be corrected.
            licence="Apache-2.0",
            labels=tuple(RFDETR_LABELS.values()),
            input_size=(resolution, resolution),
            accepts=(PixelFormat.RGB24,),
            device=device,
            weights=weights,
            meta={"variant": variant, "class_name": class_name},
        )
        super().__init__(
            spec,
            score_threshold=score_threshold,
            labels=labels,
            max_detections=max_detections,
        )
        self._variant = variant
        self._model: Any = None

    def _load(self) -> None:
        weights = self._spec.weights
        if not weights:
            raise DetectorUnavailable(
                "RF-DETR needs an explicit local checkpoint: set "
                "detector.weights in the camera config. Veyviz does not "
                "download weights at runtime -- the checkpoint is baked into "
                "the image or mounted on the vision-models volume, so that "
                "every box runs the checkpoint that was validated."
            )
        if not os.path.exists(weights):
            raise DetectorUnavailable(
                f"RF-DETR checkpoint not found at {weights!r}. Copy the "
                "validated .pth onto the vision-models volume."
            )
        try:
            import rfdetr  # noqa: F401  (optional dependency, imported lazily)
        except ImportError as exc:
            raise DetectorUnavailable(
                "the 'rfdetr' package is not installed. It is an optional "
                "dependency (see the commented block in "
                "edge-vision/requirements.txt) because CI runs the pipeline "
                "against the scripted detector, with no torch and no weights. "
                f"Install it on the box: pip install rfdetr. ({exc})"
            ) from exc

        class_name = self._spec.meta["class_name"]
        try:
            factory = getattr(rfdetr, class_name)
        except AttributeError as exc:  # pragma: no cover - version drift
            raise DetectorUnavailable(
                f"the installed rfdetr package has no {class_name}; the "
                "variant names moved between releases. Pin rfdetr and update "
                "RFDETR_VARIANTS in this file together."
            ) from exc
        self._model = factory(
            pretrain_weights=self._spec.weights, device=self._spec.device
        )
        self._model.optimize_for_inference()

    def _raw_detect(self, frame: Frame) -> Sequence[Detection]:
        # rfdetr's predict() takes an HxWx3 RGB array and returns a supervision
        # Detections object: xyxy in the *input image's* coordinates, so no
        # rescaling is needed as long as we hand it the full frame.
        result = self._model.predict(frame.data, threshold=self.score_threshold)
        out: List[Detection] = []
        for box, class_id, score in zip(
            result.xyxy, result.class_id, result.confidence
        ):
            label = RFDETR_LABELS.get(int(class_id))
            if label is None:
                continue
            x1, y1, x2, y2 = (float(v) for v in box)
            out.append(
                Detection(
                    label=label,
                    score=float(score),
                    box=BBox(x1, y1, x2, y2),
                    class_id=int(class_id),
                )
            )
        return out

    def close(self) -> None:
        self._model = None
        super().close()

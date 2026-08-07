"""Name -> detector, for config files.

A camera config says ``detector: {backend: rfdetr-nano, weights: /models/...}``
and this is what turns that into an object. Two things it does that a plain
`getattr` would not:

* **Nothing is imported until it is asked for.** Loading the registry must not
  drag torch into a process that is only going to run the scripted detector.
* **An unknown backend fails with the list of known ones**, at config load,
  which is the only moment anybody is looking.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List

from models.base import Detector, DetectorSpec, LicenceRefused, is_network_copyleft

__all__ = ["build_detector", "known_backends", "register_backend"]


def _scripted(**kw: Any) -> Detector:
    from models.fake import ScriptedDetector

    return ScriptedDetector(kw.pop("script", {}), **kw)


def _walker(**kw: Any) -> Detector:
    from models.fake import WalkerDetector

    return WalkerDetector(**kw)


def _null(**kw: Any) -> Detector:
    from models.fake import NullDetector

    return NullDetector(**kw)


def _rfdetr(variant: str) -> Callable[..., Detector]:
    def build(**kw: Any) -> Detector:
        from models.rfdetr import RFDetrDetector

        return RFDetrDetector(variant=variant, **kw)

    return build


_BACKENDS: Dict[str, Callable[..., Detector]] = {
    "scripted": _scripted,
    "walker": _walker,
    "null": _null,
    "rfdetr-nano": _rfdetr("nano"),
    "rfdetr-small": _rfdetr("small"),
    "rfdetr-base": _rfdetr("base"),
    "rfdetr-medium": _rfdetr("medium"),
    "rfdetr-large": _rfdetr("large"),
}


def known_backends() -> List[str]:
    return sorted(_BACKENDS)


def register_backend(name: str, factory: Callable[..., Detector]) -> None:
    """Add a backend at runtime.

    Exists for a customer-specific model on one site without a fork. The
    licence check in `build_detector` still applies to whatever it returns.
    """
    if name in _BACKENDS:
        raise ValueError(f"backend {name!r} is already registered")
    _BACKENDS[name] = factory


def build_detector(backend: str, **kwargs: Any) -> Detector:
    """Construct a detector by name and re-check its licence.

    `DetectorSpec` already refuses an AGPL licence at construction, so this is
    belt and braces -- but the braces are cheap and the failure they catch
    (a backend registered from outside this file that builds its spec by hand)
    is the one nobody would think to test.
    """
    try:
        factory = _BACKENDS[backend]
    except KeyError:
        raise ValueError(
            f"unknown detector backend {backend!r}; known: {known_backends()}"
        ) from None
    detector = factory(**kwargs)
    spec: DetectorSpec = detector.spec
    if is_network_copyleft(spec.licence):  # pragma: no cover - defence in depth
        raise LicenceRefused(
            f"backend {backend!r} produced a detector licensed {spec.licence!r}"
        )
    return detector

"""Synthetic fixtures for the retail rule set.

**Everything in this package is synthetic and the accuracy figures measured
against it are not a benchmark.** They are frames drawn by arithmetic, found
again by a colour search, and scored against labels written by hand in the
scene JSON. What they prove is that the tracker, the geometry, the rule engine
and the non-scan correlator do the right thing with detections that arrive with
occlusion, dropout, stream gaps and spurious blobs in them. What they cannot
prove is anything at all about a real model on real footage of a real shop.

`docs/phase-6-review.md` states the difference in full, including exactly what
has to be re-measured on recorded store video before any number from here is
shown to a customer.

Modules:

* `render` -- scene JSON to RGB24 frames, deterministically.
* `detector` -- a `Detector` that finds the rendered palette in those pixels.
* `scenes` -- loading a scene and running the production pipeline over it.
* `data/` -- the scenes themselves, stimulus and hand-written ground truth.
"""

from __future__ import annotations

__all__ = ["render", "detector", "scenes"]

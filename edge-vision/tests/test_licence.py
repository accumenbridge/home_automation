"""The licence gate.

This is not a style check. Veyviz installs software on hardware in a paying
customer's house, which is distribution; AGPL-3.0 section 13 then reaches the
whole work the AGPL component is combined with. Shipping one AGPL wheel leaves
two options: open-source this entire repository, or buy a per-deployment
enterprise licence. That decision is worth a great deal of money and must never
be made accidentally by an import.

The gate works by **reading licence metadata**, not by blacklisting names. A
blacklist only ever catches the AGPL package somebody already thought of, and
the one that costs the money is the one nobody thought of. Names are hardcoded
in exactly one place -- `KNOWN_AGPL` in `pipeline/licensing.py` -- for the case
metadata cannot cover: a package whose declared licence is absent or wrong.

Run:
    PYTHONPATH=edge-vision python -m pytest edge-vision/tests/test_licence.py -q
"""

from __future__ import annotations

import ast
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models.base import DetectorSpec, LicenceRefused  # noqa: E402
from pipeline.licensing import (  # noqa: E402
    AGPL_IMPORT_ROOTS,
    KNOWN_AGPL,
    agpl_offenders,
    classify_distribution,
    find_requirement_files,
    installed_licences,
    is_network_copyleft,
    licences_from_records,
    parse_requirements,
)

EDGE_VISION = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(EDGE_VISION)


# --------------------------------------------------------------------------
# 1. The matcher itself. Everything below rests on it, so it is pinned first.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "AGPL-3.0",
        "AGPL-3.0-only",
        "AGPL-3.0-or-later",
        "agpl-3.0+",
        "GPL-3.0 OR AGPL-3.0",
        "GNU Affero General Public License v3",
        "License :: OSI Approved :: GNU Affero General Public License v3 or later (AGPLv3+)",
    ],
)
def test_agpl_expressions_are_caught(expression: str) -> None:
    assert is_network_copyleft(expression), expression


@pytest.mark.parametrize(
    "expression",
    [
        "Apache-2.0",
        "MIT",
        "BSD-3-Clause",
        "GPL-3.0-only",
        "GPL-2.0-or-later",
        "LGPL-3.0-only",
        "License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)",
        "MPL-2.0",
        "Apache-2.0 AND MIT",
    ],
)
def test_permissive_and_plain_gpl_are_not_caught(expression: str) -> None:
    """Plain GPL and LGPL are a different question and are not this gate's.

    They matter for *linking*, and the answer for ffmpeg -- the only one in the
    stack -- is that it is a separate process over a pipe. Widening this
    matcher to "GPL" would fail the build on `python-apt`, which is on every
    Debian box and is not in our process at all, and a gate that fires on
    something harmless is a gate somebody turns off.
    """
    assert not is_network_copyleft(expression), expression


def test_a_pasted_gpl3_body_does_not_trip_the_gate() -> None:
    """GPL-3.0's own text names the Affero licence in section 13.

    Publishers do paste whole licence bodies into the `License` metadata field.
    Matching on the body would mark every GPL-3.0 package as AGPL, the gate
    would go red for reasons nobody could act on, and it would be disabled
    within a week. Only the head of the field is read.
    """
    body = (
        "GNU GENERAL PUBLIC LICENSE\n"
        "Version 3, 29 June 2007\n"
        "\n"
        "  13. Use with the GNU Affero General Public License.\n"
        "  Notwithstanding any other provision of this License, you have "
        "permission to link or combine any covered work with a work licensed "
        "under version 3 of the GNU Affero General Public License into a "
        "single combined work, and to convey the resulting work.\n"
    ) + ("padding to make this look like a real licence body. " * 20)
    result = classify_distribution(
        "somepkg", "1.0", license_expression=None, classifiers=[], license_field=body
    )
    assert not result.agpl
    assert "title" in result.evidence


def test_an_agpl_body_is_still_caught_by_its_title() -> None:
    body = (
        "GNU AFFERO GENERAL PUBLIC LICENSE\n"
        "Version 3, 19 November 2007\n"
    ) + ("preamble text. " * 40)
    result = classify_distribution(
        "somepkg", "1.0", license_expression=None, classifiers=[], license_field=body
    )
    assert result.agpl


# --------------------------------------------------------------------------
# 2. Evidence precedence: an explicit SPDX expression beats a stale classifier.
# --------------------------------------------------------------------------


def test_license_expression_wins_over_classifier() -> None:
    result = classify_distribution(
        "pkg",
        "1.0",
        license_expression="AGPL-3.0-only",
        classifiers=["License :: OSI Approved :: MIT License"],
        license_field="MIT",
    )
    assert result.agpl
    assert result.evidence == "License-Expression"


def test_classifier_is_used_when_no_expression() -> None:
    result = classify_distribution(
        "pkg",
        "1.0",
        license_expression=None,
        classifiers=[
            "Programming Language :: Python :: 3",
            "License :: OSI Approved :: GNU Affero General Public License v3",
        ],
        license_field=None,
    )
    assert result.agpl
    assert result.evidence == "Classifier"


def test_a_package_with_no_licence_metadata_is_reported_not_guessed() -> None:
    """Silence is not consent, but it is also not an accusation.

    A package with no licence statement is flagged `unknown` and listed. It
    does not fail the build on its own -- several stdlib-adjacent distributions
    on a Debian box state nothing -- but it is visible, which is the point.
    """
    result = classify_distribution(
        "pkg", "1.0", license_expression=None, classifiers=[], license_field=None
    )
    assert result.unknown
    assert not result.agpl


# --------------------------------------------------------------------------
# 3. The hardcoded table: only for what metadata cannot say.
# --------------------------------------------------------------------------


def test_known_table_catches_a_package_with_no_metadata_at_all() -> None:
    result = classify_distribution(
        "ultralytics",
        "8.3.0",
        license_expression=None,
        classifiers=[],
        license_field=None,
    )
    assert result.agpl
    assert result.evidence == "known-agpl table"


def test_known_table_overrides_metadata_that_lies() -> None:
    """A wheel that declares MIT and is not MIT is still not shippable."""
    records = [("ultralytics", "8.3.0", "MIT", [], None)]
    [result] = licences_from_records(records)
    assert result.agpl
    assert "overridden" in result.expression


def test_every_table_entry_carries_a_reason() -> None:
    """An entry nobody can justify is an entry nobody can ever remove."""
    for name, reason in KNOWN_AGPL.items():
        assert name == name.lower(), f"{name} must be normalised lower-case"
        assert len(reason) > 40, f"{name} needs a real reason, got {reason!r}"
        assert "AGPL" in reason, f"{name}'s reason should state the licence"


def test_the_table_is_a_supplement_not_the_mechanism() -> None:
    """Guards against this gate degenerating into a three-name blacklist.

    If someone deletes the metadata reading and leaves the table, this fails:
    an invented AGPL package that is not in the table must still be caught.
    """
    records = [("brand-new-model-lib", "0.1", "AGPL-3.0-or-later", [], None)]
    [result] = licences_from_records(records)
    assert result.agpl
    assert result.name.lower() not in KNOWN_AGPL


# --------------------------------------------------------------------------
# 4. The gate proper: the installed environment and the declared dependencies.
# --------------------------------------------------------------------------


def test_no_agpl_package_is_installed() -> None:
    offenders = agpl_offenders()
    assert not offenders, "AGPL packages installed:\n" + "\n".join(
        "  " + p.describe() for p in offenders
    )


def test_the_audit_actually_saw_the_environment() -> None:
    """A gate that scanned nothing passes vacuously. This is the tripwire."""
    packages = installed_licences()
    assert len(packages) > 5, (
        "the licence audit found almost no packages; importlib.metadata is not "
        "seeing this environment and the AGPL check above proves nothing"
    )
    names = {p.name.lower() for p in packages}
    assert "pytest" in names, sorted(names)


def _declared_requirements() -> list:
    files = find_requirement_files(REPO_ROOT)
    assert files, f"no requirements files found under {REPO_ROOT}"
    out = []
    for path in files:
        out.extend(parse_requirements(path))
    return out


def test_no_declared_dependency_anywhere_in_the_repo_is_agpl() -> None:
    """Declared dependencies, including the commented-out optional ones.

    Commenting a dependency out does not make it acceptable: it is what
    somebody uncomments on the box at 9 p.m. during a site visit.
    """
    installed = {p.name.lower().replace("_", "-"): p for p in installed_licences()}
    offenders = []
    unverified = []
    for req in _declared_requirements():
        key = req.name.lower().replace("_", "-")
        if key in KNOWN_AGPL:
            offenders.append(f"{req.path}:{req.lineno}: {req.line} (KNOWN_AGPL)")
            continue
        package = installed.get(key)
        if package is None:
            unverified.append(f"{req.path}:{req.lineno}: {req.name}")
            continue
        if package.agpl:
            offenders.append(
                f"{req.path}:{req.lineno}: {req.line} -> {package.describe()}"
            )
    assert not offenders, "AGPL dependencies declared:\n" + "\n".join(offenders)
    # Not a failure: an optional dependency for the RK3588 build is not
    # installed in CI and cannot have its metadata read here. Printed so the
    # unchecked surface is visible rather than assumed empty.
    if unverified:
        print(
            "\nnot installed here, licence not verifiable from metadata:\n"
            + "\n".join("  " + u for u in unverified)
        )


def test_edge_vision_requirements_are_the_ones_being_audited() -> None:
    """The file this workflow owns must actually be in the audited set."""
    path = os.path.join(EDGE_VISION, "requirements.txt")
    assert path in find_requirement_files(REPO_ROOT)
    declared = {r.name.lower() for r in parse_requirements(path)}
    assert "pyyaml" in declared, declared
    # The real detector is declared as an optional, commented dependency and
    # the parser must still see it -- that is the whole point of parsing them.
    assert "rfdetr" in declared, declared
    assert not (declared & set(KNOWN_AGPL)), declared


# --------------------------------------------------------------------------
# 5. Code, not just packages: a vendored AGPL tree has no metadata to read.
# --------------------------------------------------------------------------


def _python_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for filename in filenames:
            if filename.endswith(".py"):
                yield os.path.join(dirpath, filename)


def test_no_module_imports_an_agpl_package() -> None:
    """Catches `import ultralytics` in a tree copied in by hand.

    A vendored directory never passes through pip, so it has no metadata and
    the environment audit above is blind to it. The import graph is not.
    """
    offenders = []
    for path in _python_files(EDGE_VISION):
        tree = ast.parse(open(path, "r", encoding="utf-8").read(), filename=path)
        for node in ast.walk(tree):
            roots = []
            if isinstance(node, ast.Import):
                roots = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                roots = [node.module.split(".")[0]]
            for root in roots:
                if root in AGPL_IMPORT_ROOTS:
                    rel = os.path.relpath(path, REPO_ROOT)
                    offenders.append(f"{rel}:{node.lineno}: import {root}")
    assert not offenders, "AGPL imports:\n" + "\n".join(offenders)


# --------------------------------------------------------------------------
# 6. Runtime: the detector object itself has to answer for its licence.
# --------------------------------------------------------------------------


def test_a_detector_declaring_agpl_cannot_be_constructed() -> None:
    with pytest.raises(LicenceRefused) as excinfo:
        DetectorSpec(name="yolo-something", licence="AGPL-3.0", labels=("person",))
    assert "AGPL" in str(excinfo.value)


def test_a_detector_must_declare_a_licence_at_all() -> None:
    with pytest.raises(ValueError):
        DetectorSpec(name="mystery", licence="", labels=("person",))


def test_the_shipped_detectors_are_permissively_licensed() -> None:
    from models.fake import NullDetector
    from models.rfdetr import RFDetrDetector

    # RF-DETR is constructed, not loaded: construction states the licence,
    # loading needs weights this environment does not have.
    for detector in (NullDetector(), RFDetrDetector(variant="nano", weights=None)):
        assert not is_network_copyleft(detector.spec.licence)
        assert detector.spec.licence == "Apache-2.0"


def test_the_reason_rf_detr_was_chosen_is_written_down() -> None:
    """If the rationale is only in a commit message, it is already lost."""
    import models.rfdetr as rfdetr_module

    doc = (rfdetr_module.__doc__ or "").upper()
    assert "AGPL" in doc and "APACHE" in doc
    requirements = open(
        os.path.join(EDGE_VISION, "requirements.txt"), encoding="utf-8"
    ).read().upper()
    assert "AGPL" in requirements

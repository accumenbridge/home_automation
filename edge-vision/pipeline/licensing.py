"""The licence audit, as code rather than as a policy document.

**Why this is in the shipped package and not only in a test.** The rule it
enforces is a business rule: Veyviz installs this software on hardware in a
customer's house, which is distribution, and AGPL-3.0 section 13 then reaches
the entire work the AGPL component is combined with. The two honest outcomes of
shipping an AGPL model wrapper are open-sourcing this repository or buying a
per-deployment enterprise licence. Neither should ever happen because somebody
typed `pip install` in a hurry on a Friday.

**How it decides**, in priority order, per installed distribution:

1. ``License-Expression`` (PEP 639). An SPDX expression the publisher stated
   deliberately. Authoritative.
2. ``License ::`` trove classifiers. Also deliberate, also authoritative, and
   the only signal older wheels carry.
3. The free-text ``License`` field. Frequently a whole licence text pasted into
   a header, so only its first lines are read -- the body of GPL-3.0 mentions
   the Affero licence in section 13, and matching on that would fail the build
   for every GPL package in the environment.
4. A small hardcoded table, for the one thing metadata cannot do: name a
   package whose declared metadata is absent or wrong.

The table is a **supplement, not the mechanism**. The mechanism is reading
metadata, because the next AGPL package to appear will have a name nobody
thought to blacklist. Anything found by the table alone is reported as such, so
a reviewer can see how thin that evidence is.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "PackageLicence",
    "DeclaredRequirement",
    "is_network_copyleft",
    "classify_distribution",
    "licences_from_records",
    "iter_installed_records",
    "MetadataRecord",
    "installed_licences",
    "agpl_offenders",
    "parse_requirements",
    "find_requirement_files",
    "KNOWN_AGPL",
    "AGPL_IMPORT_ROOTS",
]

#: Matches the AGPL family and nothing else. ``\bAGPL\b`` cannot match inside
#: "LGPL" or "GPL-3.0-only"; "Affero" catches the spelled-out form that trove
#: classifiers and old setup.py files use. Plain GPL and LGPL are deliberately
#: not this gate's business: they raise a different question (does it run in
#: our process, or as a separate program over a pipe -- ffmpeg is the latter)
#: and conflating the two would make the gate fire on half of Debian.
_AGPL_RE = re.compile(r"\bAGPL\b|AFFERO", re.IGNORECASE)

#: Packages whose *metadata cannot be trusted or does not exist*. Each entry
#: states why it is here, because an entry with no reason is one nobody can
#: ever safely remove.
KNOWN_AGPL: Dict[str, str] = {
    "ultralytics": (
        "AGPL-3.0. The YOLOv5/v8/v11/v12/YOLO26 implementation. Some wheels "
        "ship with an empty License field and no licence classifier, so "
        "metadata alone would let it through."
    ),
    "ultralytics-thop": (
        "AGPL-3.0. Ultralytics' fork of THOP, pulled in as a dependency of "
        "ultralytics rather than installed deliberately."
    ),
    "yolov5": (
        "AGPL-3.0. The PyPI mirror of Ultralytics YOLOv5; its metadata has "
        "shifted between GPL-3.0 and AGPL-3.0 across releases."
    ),
}

#: Import roots that belong to AGPL distributions. Used to catch a package
#: vendored into the tree by hand, which never passes through pip and so has no
#: metadata to read at all.
AGPL_IMPORT_ROOTS: Tuple[str, ...] = ("ultralytics", "yolov5", "thop")


def is_network_copyleft(text: str) -> bool:
    """True if a licence expression or free-text field names the AGPL."""
    return bool(_AGPL_RE.search(text or ""))


@dataclass(frozen=True)
class PackageLicence:
    name: str
    version: str
    #: Best available licence statement -- an SPDX expression where one exists,
    #: otherwise the classifier or the free-text field it came from.
    expression: str
    #: Which of the four sources above produced ``expression``.
    evidence: str
    agpl: bool

    @property
    def unknown(self) -> bool:
        return self.evidence == "none"

    def describe(self) -> str:
        return (
            f"{self.name} {self.version}: {self.expression or '<no licence stated>'} "
            f"(from {self.evidence})"
        )


@dataclass(frozen=True)
class DeclaredRequirement:
    """One dependency named in a requirements file."""

    name: str
    line: str
    path: str
    lineno: int
    #: Commented-out lines are still declarations: they are what somebody will
    #: uncomment on the box. Commenting an AGPL dependency does not make it
    #: acceptable, so they are audited too.
    optional: bool


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def _first_lines(text: str, count: int = 4) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return " ".join(lines[:count])


def classify_distribution(
    name: str,
    version: str,
    *,
    license_expression: Optional[str],
    classifiers: Sequence[str],
    license_field: Optional[str],
) -> PackageLicence:
    """Decide one package's licence from its metadata. Pure; easy to test."""
    key = _normalise(name)

    if license_expression:
        return PackageLicence(
            name=name,
            version=version,
            expression=license_expression.strip(),
            evidence="License-Expression",
            agpl=is_network_copyleft(license_expression),
        )

    licence_classifiers = [c for c in classifiers if c.startswith("License ::")]
    if licence_classifiers:
        joined = "; ".join(licence_classifiers)
        return PackageLicence(
            name=name,
            version=version,
            expression=joined,
            evidence="Classifier",
            agpl=any(is_network_copyleft(c) for c in licence_classifiers),
        )

    if license_field and license_field.strip():
        # A pasted licence *body* is not a licence *name*. Above 300 characters
        # this is a body, and only its title -- the first two non-empty lines,
        # which is where every FSF licence puts its name and version -- is
        # matched. GPL-3.0's section 13 refers to the Affero licence by name,
        # and matching the body would mark every GPL package in the
        # environment as AGPL. A gate that fires on things nobody can act on
        # gets switched off, and then it catches nothing at all.
        long_text = len(license_field) > 300
        head = _first_lines(license_field, 2 if long_text else 6)
        return PackageLicence(
            name=name,
            version=version,
            expression=head + (" [...]" if long_text else ""),
            evidence="License (free text)" + (" title" if long_text else ""),
            agpl=is_network_copyleft(head),
        )

    if key in KNOWN_AGPL:
        return PackageLicence(
            name=name,
            version=version,
            expression="AGPL-3.0 (per KNOWN_AGPL)",
            evidence="known-agpl table",
            agpl=True,
        )

    return PackageLicence(
        name=name, version=version, expression="", evidence="none", agpl=False
    )


#: (name, version, License-Expression, classifiers, License) as read from one
#: distribution's metadata. Separating the reading from the deciding is what
#: lets the deciding be tested against a package that is not installed here --
#: including the AGPL ones, which must never be installed here.
MetadataRecord = Tuple[str, str, Optional[str], Sequence[str], Optional[str]]


def iter_installed_records() -> Iterable[MetadataRecord]:
    """Read every distribution importlib.metadata can see."""
    import importlib.metadata as md

    for dist in md.distributions():
        try:
            meta = dist.metadata
        except Exception:  # noqa: BLE001 - a broken .dist-info must not hide others
            continue
        name = meta["Name"]
        if not name:
            # A .dist-info with no Name is corrupt. Skipping it silently would
            # be the one case this audit is blind to, so it is reported under
            # a name that cannot collide with a real package.
            name = f"<unnamed at {getattr(dist, '_path', '?')}>"
        yield (
            name,
            meta["Version"] or "?",
            meta.get("License-Expression"),
            meta.get_all("Classifier") or [],
            meta.get("License"),
        )


def licences_from_records(records: Iterable[MetadataRecord]) -> List[PackageLicence]:
    """Classify a set of metadata records, applying the known-AGPL table last."""
    out: Dict[str, PackageLicence] = {}
    for name, version, expression, classifiers, license_field in records:
        licence = classify_distribution(
            name,
            version,
            license_expression=expression,
            classifiers=classifiers,
            license_field=license_field,
        )
        key = _normalise(licence.name)
        # A package can be installed twice (a system copy and a venv copy).
        # Keep the one that looks worse: an audit that reports the innocent
        # copy of a package is an audit that missed the guilty one.
        existing = out.get(key)
        if existing is None or (licence.agpl and not existing.agpl):
            out[key] = licence
    # The table applies even when metadata claimed something else: these are
    # exactly the packages whose metadata has been observed to be wrong.
    for key, reason in KNOWN_AGPL.items():
        found = out.get(key)
        if found is not None and not found.agpl:
            out[key] = PackageLicence(
                name=found.name,
                version=found.version,
                expression=f"{found.expression} -- overridden: {reason}",
                evidence="known-agpl table (metadata contradicted)",
                agpl=True,
            )
    return sorted(out.values(), key=lambda p: p.name.lower())


def installed_licences() -> List[PackageLicence]:
    """Every installed distribution, classified.

    The *installed environment*, not the declared one: a wheel vendored onto an
    RK3588 by hand appears here and in no requirements file, and that is
    exactly the path by which an AGPL package arrives without review.
    """
    return licences_from_records(iter_installed_records())


def agpl_offenders() -> List[PackageLicence]:
    return [p for p in installed_licences() if p.agpl]


_REQ_LINE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?P<extras>\[[^\]]*\])?\s*"
    r"(?P<spec>[<>=!~][^#;]*)?"
)
_COMMENTED_REQ = re.compile(
    r"^#\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?P<extras>\[[^\]]*\])?\s*"
    r"(?P<spec>[<>=!~]=?[^#;]*)"
)


def parse_requirements(path: str) -> List[DeclaredRequirement]:
    """Names declared in a requirements file, including commented-out ones.

    Not a full PEP 508 parser and not trying to be: it needs the *name*, and
    the shapes it must survive are `pkg==1.2`, `pkg[extra]>=1`, `-r other.txt`,
    a URL, and a commented optional block.
    """
    out: List[DeclaredRequirement] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            if line.startswith("-"):
                continue  # -r / -e / --index-url: not a name we can audit here
            if line.startswith("#"):
                match = _COMMENTED_REQ.match(line)
                if match:
                    out.append(
                        DeclaredRequirement(
                            name=match.group("name"),
                            line=line,
                            path=path,
                            lineno=lineno,
                            optional=True,
                        )
                    )
                continue
            match = _REQ_LINE.match(line)
            if not match:
                continue
            out.append(
                DeclaredRequirement(
                    name=match.group("name"),
                    line=line.split("#")[0].strip(),
                    path=path,
                    lineno=lineno,
                    optional=False,
                )
            )
    return out


def find_requirement_files(root: str) -> List[str]:
    """Every `requirements*.txt` in the tree, skipping virtualenvs and VCS."""
    skip = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
    found: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames if d not in skip and not d.startswith(".venv")
        ]
        for filename in filenames:
            if filename.startswith("requirements") and filename.endswith(".txt"):
                found.append(os.path.join(dirpath, filename))
    return sorted(found)

"""Make ``tools/`` importable, the way tools/lint_firmware.py already does.

There is no ``tools/__init__.py`` and there should not be one: these are scripts
run as ``tools/provision.py``, not a package anybody installs. Deliberately no
``__init__.py`` in this directory either -- ``hub/tests`` already claims the
package name ``tests``, and a second one would collide the moment somebody runs
both suites in a single pytest session.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
for path in (REPO, REPO / "tools"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

"""``python3 -m cloud.migrations ...`` -- see :mod:`cloud.migrations.runner`."""

from __future__ import annotations

import sys

from cloud.migrations.runner import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

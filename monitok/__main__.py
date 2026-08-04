"""``python -m monitok`` entry point.

All command dispatch lives in :mod:`monitok.main` (serve /
parse / cli); this module exists only so the module invocation
works identically::

    python -m monitok serve
    python -m monitok parse --file <path> --limit <n>
    python -m monitok cli --period day
"""

import sys

from monitok.main import main

if __name__ == "__main__":
    sys.exit(main())

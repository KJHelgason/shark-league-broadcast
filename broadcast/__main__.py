"""Run Demon Broadcast server via ``python -m broadcast``."""

from __future__ import annotations

import sys

from broadcast.server.cli import main

if __name__ == "__main__":
    sys.exit(main())

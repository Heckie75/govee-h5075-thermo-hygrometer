#!/usr/bin/env python3
"""Compatibility launcher for the packaged Govee CLI."""

import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).with_name("src")))

from govee_h5075.cli import main


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Entry point. Run with an explicit interpreter and -I (see the installed wrapper)."""
import os
import sys

if sys.version_info < (3, 8):
    sys.stderr.write("agenthub needs Python >= 3.8 (this is %s)\n" % sys.version.split()[0])
    sys.exit(2)

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from agenthub.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())

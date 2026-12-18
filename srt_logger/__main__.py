"""Module entry point for `python -m srt_logger`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())

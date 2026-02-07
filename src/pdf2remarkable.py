"""Backward-compatible entry point.

The project was renamed to `file2rm` and now supports EPUB.
This module keeps the old console script (`pdf2remarkable`) working.
"""

from __future__ import annotations

from .file2rm import main


if __name__ == "__main__":
    raise SystemExit(main())

"""Thin entry shim so `uv run main.py` keeps working; logic lives in the
soundpush package (also runnable as `python -m soundpush`)."""

from soundpush.cli import main

if __name__ == "__main__":
    main()

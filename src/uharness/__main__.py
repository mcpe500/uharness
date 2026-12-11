"""Allow `python -m uharness` to invoke the trusted CLI."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
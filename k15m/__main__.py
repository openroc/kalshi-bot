"""Allow `python -m k15m` in addition to `python -m k15m.main`."""

from .main import main

if __name__ == "__main__":
    raise SystemExit(main())

"""Compatibility entry point for the practice set in the installed package."""
from litsearch.reference_demo import main, run

__all__ = ["main", "run"]


if __name__ == "__main__":
    raise SystemExit(main())

"""Refresh all four Navidad files in output/ in one pass."""

from lottery_pipeline import main

if __name__ == "__main__":
    raise SystemExit(main(["update", "navidad", "--confirm-year", "2026"]))

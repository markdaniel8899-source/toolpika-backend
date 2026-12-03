"""CLI runner for the Toolpika True RAG Autoblog Pipeline.

Usage:
    python scripts/run_autoblog.py
    python scripts/run_autoblog.py --dry-run
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Ensure backend/ is on the path when run as a script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.autoblog.orchestrator import main  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the Toolpika True RAG Autoblog Pipeline."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate the full article without writing to Supabase or firing the webhook.",
    )
    return parser.parse_args()


def main_cli() -> None:
    args = parse_args()
    main(dry_run=args.dry_run)


if __name__ == "__main__":
    main_cli()

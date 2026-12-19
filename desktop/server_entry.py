"""Entry point for the frozen server (see server.spec)."""
import sys

from novel_review.cli import main

if __name__ == "__main__":
    sys.exit(main())

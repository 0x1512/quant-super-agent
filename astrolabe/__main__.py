"""``python -m astrolabe`` entry point (the only supported invocation)."""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())

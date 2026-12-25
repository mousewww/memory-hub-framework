"""Allow `python -m memory_hub`."""
import sys
from memory_hub.cli import main

if __name__ == "__main__":
    sys.exit(main())

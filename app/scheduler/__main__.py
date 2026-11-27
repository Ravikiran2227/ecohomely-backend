import sys

from app.scheduler.runner import main

# Guarded: importing this module (e.g. a package walk) must not start the CLI.
if __name__ == "__main__":
    sys.exit(main())

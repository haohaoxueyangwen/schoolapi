"""Source-package entry point: uv run schoolapi.py [server options]."""
import runpy
import sys
from pathlib import Path

if __name__ == "__main__":
    server = Path(__file__).resolve().parent / "server"
    sys.path.insert(0, str(server))
    runpy.run_path(str(server / "main.py"), run_name="__main__")

"""Entrada de compatibilidade. A implementação fica em app/main.py."""
from pathlib import Path
import runpy
import sys


if __name__ == "__main__":
    app = Path(__file__).resolve().parent / "app"
    sys.path.insert(0, str(app))
    runpy.run_path(str(app / "main.py"), run_name="__main__")

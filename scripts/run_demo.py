"""Offline-capable demo: python scripts/run_demo.py [--offline]"""
import sys
from app.cli import main
if __name__ == "__main__":
    sys.exit(main(["demo", *sys.argv[1:]]))

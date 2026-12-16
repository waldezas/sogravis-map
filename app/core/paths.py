"""Stable project paths for source and packaged layouts."""
from pathlib import Path
import sys

PROJECT_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))

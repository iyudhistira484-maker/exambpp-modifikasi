"""Supaya `pytest` dari root bisa mengimpor paket `app`."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

"""Deployment-specific settings (sheet IDs, endpoints, contact addresses).

Values live in config.json at the repo root; copy config.example.json to start.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_PATH = ROOT / "config.json"
if not _PATH.exists():
    raise SystemExit(f"Missing {_PATH}: copy config.example.json to config.json and fill it in.")
CONFIG = json.loads(_PATH.read_text(encoding="utf-8"))

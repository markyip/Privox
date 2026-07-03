#!/usr/bin/env python3
"""Thin wrapper; full implementation lives in src/benchmark_ct2_asr.py. (v1.1)

Prefer integrated run (same BASE_DIR / env as the app):
  python src/voice_input.py --benchmark-ct2-asr [args]
  pixi run start -- --benchmark-ct2-asr [args]
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from benchmark_ct2_asr import main

if __name__ == "__main__":
    raise SystemExit(main(argv=sys.argv[1:], base_dir=str(_ROOT)))

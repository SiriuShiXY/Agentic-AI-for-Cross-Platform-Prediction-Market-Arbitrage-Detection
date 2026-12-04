"""Where the Fed backtest reads and writes. Every script of this folder imports these three names.

    FED        the Fed data folder (order books and trades of every Fed contract, 2026-05-14..22);
               env FED_FOLDER, default /Volumes/T7/data/Fed
    WORK       where the outputs go (out_b/, review/); env FED_BACKTEST_WORK, default ./work beside this file
    REPO_ROOT  this repository (the replay itself is experiments/fed_replay/replay.py)
"""
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FED = os.environ.get("FED_FOLDER", "/Volumes/T7/data/Fed")
WORK = os.environ.get("FED_BACKTEST_WORK", str(Path(__file__).resolve().parent / "work"))

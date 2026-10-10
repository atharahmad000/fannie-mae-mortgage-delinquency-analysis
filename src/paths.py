"""Configurable locations. Nothing under data/, work/ or reports/ is tracked by Git."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_FILE = Path(os.environ.get('LOAN_DATA_FILE', ROOT / 'data' / 'raw' / '2025Q1.csv'))
WORK_DIR = Path(os.environ.get('ANALYSIS_WORK_DIR', ROOT / 'work'))
REPORT_DIR = Path(os.environ.get('ANALYSIS_REPORT_DIR', ROOT / 'reports'))

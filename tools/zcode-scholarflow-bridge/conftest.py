"""Run these tests without installing the reading server or a desktop plugin."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".zcode/skills/scholarflow-pdf-fetcher/scripts"))

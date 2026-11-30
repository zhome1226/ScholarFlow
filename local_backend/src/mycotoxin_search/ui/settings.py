"""Release checkout paths; no external configuration, credentials, or services."""
from pathlib import Path


APP_ID = "scholarflow-local-reading"
SEED_RELATIVE = Path("local_data", "seed.jsonl")
CATALOG_RELATIVE = Path("local_data", "pdfs", "catalog.csv")


def project_root() -> Path:
    return Path(__file__).resolve().parents[3]

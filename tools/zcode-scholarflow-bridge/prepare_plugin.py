"""Build a local ZCode marketplace pinned to this ScholarFlow Python environment."""
import argparse
import json
from pathlib import Path
import shutil
import sys


ROOT = Path(__file__).resolve().parent
FILES = (
    "marketplace.json", "bridge.py", "mcp_stdio.py", "publisher_api.py", "receipt.py",
    "skills/scholarflow-pdf-fetcher/SKILL.md",
    "skills/scholarflow-pdf-fetcher/scripts/iab_pdf_autosave.mjs",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New local marketplace directory outside the checkout")
    dest = parser.parse_args().output.expanduser().resolve()
    if dest.is_relative_to(ROOT.parents[1]) or dest.exists():
        parser.error("Choose a new directory outside the ScholarFlow checkout.")
    try:
        import pypdf
        from receipt import check_pdf
    except ImportError:
        parser.error("Run with the Python interpreter from ScholarFlow's local_backend/.venv.")

    manifest = Path(".zcode-plugin/plugin.json")
    config = json.loads((ROOT / manifest).read_text(encoding="utf-8"))
    config["mcpServers"]["queue"]["command"] = sys.executable
    dest.mkdir(parents=True)
    for rel in FILES:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dest / rel)
    (dest / manifest).parent.mkdir()
    (dest / manifest).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print(dest)


if __name__ == "__main__":
    main()

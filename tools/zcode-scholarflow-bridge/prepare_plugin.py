"""Build the optional MCP queue plugin around the standalone ZCode skill."""
import argparse
import json
from pathlib import Path
import shutil
import sys


ROOT = Path(__file__).resolve().parent
SKILL = ROOT.parents[1] / ".zcode" / "skills" / "scholarflow-pdf-fetcher"
FILES = ("marketplace.json", "bridge.py", "mcp_stdio.py")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New local marketplace directory outside the checkout")
    dest = parser.parse_args().output.expanduser().resolve()
    if dest.is_relative_to(ROOT.parents[1]) or dest.exists():
        parser.error("Choose a new directory outside the ScholarFlow checkout.")
    sys.path.insert(0, str(SKILL / "scripts"))
    from setup_runtime import ensure_runtime
    python = ensure_runtime()

    manifest = Path(".zcode-plugin/plugin.json")
    config = json.loads((ROOT / manifest).read_text(encoding="utf-8"))
    config["mcpServers"]["queue"]["command"] = str(python)
    dest.mkdir(parents=True)
    for rel in FILES:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, dest / rel)
    out = dest / "skills" / SKILL.name
    for pattern in ("SKILL.md", "README.md", "scripts/*.py", "scripts/*.mjs", "scripts/requirements.txt", "references/*.md"):
        for src in SKILL.glob(pattern):
            target = out / src.relative_to(SKILL)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
    (dest / manifest).parent.mkdir()
    (dest / manifest).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print(dest)


if __name__ == "__main__":
    main()

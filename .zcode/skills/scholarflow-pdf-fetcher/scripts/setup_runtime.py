"""Prepare the standalone runtime without changing the user's Python installation."""
from pathlib import Path
import os
import subprocess
import sys
import venv


def home():
    return Path(os.environ.get("SCHOLARFLOW_FETCH_HOME") or
                Path.home() / ".scholarflow" / "zcode-pdf").expanduser().resolve()


def ensure_runtime():
    if sys.version_info < (3, 12):
        raise SystemExit("Use Python 3.12 or newer.")
    requirements = Path(__file__).with_name("requirements.txt")
    env = home() / "runtime-v1"
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.EnvBuilder(with_pip=True).create(env)
    check = (
        "from importlib.metadata import version; import sys; "
        "sys.exit(not all(version(k)==v for k,v in "
        "(s.split('==') for s in sys.argv[1:])))"
    )
    pins = requirements.read_text(encoding="utf-8").split()
    if subprocess.run([python, "-I", "-c", check, *pins], stderr=subprocess.DEVNULL).returncode:
        subprocess.run([python, "-I", "-m", "pip", "install", "--disable-pip-version-check",
                        "--only-binary=:all:", "-r", requirements], stdout=sys.stderr, check=True)
    return python


if __name__ == "__main__":
    print(ensure_runtime())

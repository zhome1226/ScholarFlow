"""Install and run the Windows checkout's default local app."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys


ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "local_backend"
FRONTEND = ROOT / "frontend"
VENV = BACKEND / ".venv"
PYTHON = VENV / "Scripts" / "python.exe"
SETUP_STAMP = VENV / "scholarflow-setup.sha256"
INDEX = FRONTEND / "dist" / "index.html"
DEFAULT_PORT = 8765


def setup_fingerprint() -> str:
    inputs = [
        Path(__file__).resolve(),
        BACKEND / "pyproject.toml",
        *(FRONTEND / name for name in (
            "index.html", "package.json", "package-lock.json", "tsconfig.json", "vite.config.ts",
        )),
    ]
    for name in ("src", "public"):
        inputs.extend(path for path in (FRONTEND / name).rglob("*") if path.is_file())
    # An editable installation must be refreshed if the checkout moves.
    digest = hashlib.sha256(str(ROOT).encode("utf-8"))
    for path in sorted(inputs):
        digest.update(path.relative_to(ROOT).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def setup() -> None:
    fingerprint = setup_fingerprint()
    if (PYTHON.is_file() and INDEX.is_file() and SETUP_STAMP.is_file()
            and SETUP_STAMP.read_text(encoding="ascii").strip() == fingerprint):
        print("ScholarFlow dependencies and frontend are ready.", flush=True)
        return

    npm = shutil.which("npm.cmd")
    if not npm:
        raise RuntimeError("Install Node.js 22 with npm available on PATH.")
    print("Setting up ScholarFlow (the first run downloads dependencies and builds the UI)...", flush=True)
    if not PYTHON.is_file():
        subprocess.run([sys.executable, "-I", "-m", "venv", str(VENV)], check=True)
    subprocess.run(
        [str(PYTHON), "-I", "-c",
         "import sqlite3; sqlite3.connect(':memory:').execute("
         "'CREATE VIRTUAL TABLE probe USING fts5(body, tokenize=trigram)')"],
        check=True,
    )
    subprocess.run([str(PYTHON), "-I", "-m", "pip", "install", "-e", str(BACKEND)], check=True, cwd=ROOT)
    subprocess.run([str(PYTHON), "-I", "-m", "pip", "check"], check=True, cwd=ROOT)
    subprocess.run([npm, "ci", "--no-audit", "--no-fund"], check=True, cwd=FRONTEND)
    subprocess.run([npm, "run", "build"], check=True, cwd=FRONTEND)
    SETUP_STAMP.write_text(fingerprint + "\n", encoding="ascii")


def local_port(value: str) -> int:
    try:
        port = int(value)
        if 1024 <= port <= 65535:
            return port
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("port must be an integer between 1024 and 65535")


def check_available(port: int) -> None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as endpoint:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                endpoint.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            endpoint.bind(("127.0.0.1", port))
    except OSError:
        raise RuntimeError(f"Cannot use 127.0.0.1:{port}. Choose another port with --port.") from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup-only", action="store_true", help="install and build without starting a server")
    parser.add_argument("--port", type=local_port, default=DEFAULT_PORT, help="local port (default: 8765)")
    options = parser.parse_args()
    if sys.version_info < (3, 12):
        print("Install Python 3.12 and ensure it is available on PATH.", file=sys.stderr)
        return 1
    try:
        if not options.setup_only:
            check_available(options.port)
        setup()
        if options.setup_only:
            return 0
        port = str(options.port)
        print(f"Open http://127.0.0.1:{port}/ once startup completes. Press Ctrl+C to stop.", flush=True)
        environment = dict(os.environ, SCHOLARFLOW_LOCAL_PORT=port)
        return subprocess.run(
            [str(PYTHON), "-I", "-m", "uvicorn", "mycotoxin_search.ui.app:app",
             "--host", "127.0.0.1", "--port", port, "--no-access-log"],
            cwd=BACKEND, env=environment,
        ).returncode
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"ScholarFlow could not start: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

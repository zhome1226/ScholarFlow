"""Probe only the installed agent's local MCP handshake; no model turn or IAB."""
import argparse
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
from threading import Thread
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--storage", type=Path, required=True)
    parser.add_argument("--resources", type=Path, required=True, help="ZCode resources directory")
    options = parser.parse_args()
    workspace, storage = options.workspace.resolve(), options.storage.resolve()
    if workspace.parent != storage.parent or workspace.name != "workspace" or storage.name != "zcode-storage":
        parser.error("Use a dedicated smoke directory with workspace and zcode-storage siblings")
    if not (workspace / ".zcode" / "config.json").is_file() or not (storage / "cli" / "plugins").is_dir():
        parser.error("Install and enable the pilot in this isolated workspace first")
    resources = options.resources.resolve()
    env = {key: value for key, value in os.environ.items()
           if (not key.upper().startswith(("ZCODE_", "ANTHROPIC_", "OPENAI_", "BIGMODEL_", "ZAI_", "DEEPSEEK_"))
               and "API_KEY" not in key.upper())}
    env.update(ZCODE_STORAGE_DIR=str(storage), SCHOLARFLOW_BRIDGE_STATE=str(storage / "smoke-state"),
               ZCODE_BUILTIN_PROVIDER_CONFIG_FILE=str(resources / "config/provider/zcode-builtin.json"))
    proc = subprocess.Popen(["node", str(resources / "glm/zcode.cjs"), "app-server",
                             "--stdio", "--cwd", str(workspace)], cwd=workspace, env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, encoding="utf-8")
    messages = Queue()

    def read():
        for line in proc.stdout:
            try:
                messages.put(json.loads(line))
            except ValueError:
                pass
        messages.put(None)

    Thread(target=read, daemon=True).start()
    observed_methods = set()

    def request(ident, method, params):
        print(json.dumps({"id": ident, "method": method, "params": params}),
              file=proc.stdin, flush=True)
        until = time.monotonic() + 43
        while until > time.monotonic():
            try:
                message = messages.get(timeout=max(0, until - time.monotonic()))
            except Empty:
                break
            if message is None:
                raise RuntimeError("ZCode app-server exited before response")
            if isinstance(message.get("method"), str):
                observed_methods.add(message["method"])
            if message.get("id") == ident:
                return message
        raise RuntimeError(f"No ZCode response for {method}; notifications: {sorted(observed_methods)}")

    try:
        result = request(1, "mcp/list", {"workspace": {"workspaceKey": str(workspace),
                                                        "workspacePath": str(workspace)}})
        if "error" in result:
            print(json.dumps({"mcp_list_error": result["error"]}, ensure_ascii=True))
            return 1
        pilot = result.get("result", {}).get("statuses", {}).get("plugin:scholarflow-pdf-pilot:queue", {})
        observed = {"plugin_status": pilot.get("status"), "tool_count": pilot.get("toolCount"),
                    "available_status_fields": list(pilot), "model_turn": False, "desktop_iab": False}
        print(json.dumps(observed))
        return 0 if observed["plugin_status"] == "connected" and observed["tool_count"] == 4 else 1
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())

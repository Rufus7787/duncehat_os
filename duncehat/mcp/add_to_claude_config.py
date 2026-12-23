"""
add_to_claude_config.py - put the "duncehat" MCP server into the Claude desktop app's config, safely.

    python add_to_claude_config.py                 finds the config by itself
    python add_to_claude_config.py <path\to\claude_desktop_config.json>
    python add_to_claude_config.py --allow-real-mpc       Claude may also start the app on the REAL MPC (read + keys)
    python add_to_claude_config.py --allow-live-writes    ...and switch LIVE EDIT on there (POKEs into its RAM)
    python add_to_claude_config.py --demo-only            back to the safe default: virtual MPC only

What it does:
    1. finds claude_desktop_config.json (the usual places, plus AppData\Local\Claude-Data\*\),
    2. makes a backup next to it (claude_desktop_config.json.bak-<date-time>),
    3. reads it as JSON, sets mcpServers -> duncehat, keeps EVERYTHING else exactly as it was,
    4. writes it back. Run it again = it just updates the duncehat entry, nothing doubles.
"""
import glob
import json
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENTRY = {
    "command": sys.executable,                      # the Python running this script (has mcp + PySide6)
    "args": [str(HERE / "duncehat_mcp.py")],
    "env": {"DUNCEHAT_ALLOW_REAL_MPC": "0", "DUNCEHAT_ALLOW_LIVE_WRITES": "0"},
}


FLAGS = {"--allow-real-mpc", "--allow-live-writes", "--demo-only"}
ARGS = [a for a in sys.argv[1:] if a not in FLAGS]
REAL = "--allow-real-mpc" in sys.argv or "--allow-live-writes" in sys.argv
WRITES = "--allow-live-writes" in sys.argv


def find_config():
    if ARGS:
        return Path(ARGS[0])
    local, roaming = os.environ.get("LOCALAPPDATA", ""), os.environ.get("APPDATA", "")
    found = [Path(p) for p in glob.glob(os.path.join(local, "Claude-Data", "*", "claude_desktop_config.json"))]
    found += [p for p in (Path(roaming, "Claude", "claude_desktop_config.json"),
                          Path(local, "Claude", "claude_desktop_config.json")) if p.exists()]
    if not found:
        sys.exit("No claude_desktop_config.json found. Give the path: python add_to_claude_config.py <path>")
    if len(found) > 1:
        sys.exit("Found more than one, pick one and run again with its path:\n  " + "\n  ".join(map(str, found)))
    return found[0]


def main():
    path = find_config()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    data = json.loads(text) if text.strip() else {}  # stops here (no changes) if the file isn't valid JSON
    if text:
        backup = path.with_name(path.name + time.strftime(".bak-%Y%m%d-%H%M%S"))
        shutil.copy2(path, backup)
        print("backup:", backup)
    servers = data.setdefault("mcpServers", {})
    was = "updated" if "duncehat" in servers else "added"
    ENTRY["env"]["DUNCEHAT_ALLOW_REAL_MPC"] = "1" if REAL else "0"
    ENTRY["env"]["DUNCEHAT_ALLOW_LIVE_WRITES"] = "1" if WRITES else "0"
    servers["duncehat"] = ENTRY
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{was} 'duncehat' in {path}")
    print("python:", ENTRY["command"])
    print("real MPC:", "allowed" if REAL else "no (demo only)", "· live writes:", "allowed" if WRITES else "no")
    print("other MCP servers kept:", [k for k in servers if k != "duncehat"] or "none")
    print("Now quit Claude fully (tray icon too) and start it again.")


if __name__ == "__main__":
    main()

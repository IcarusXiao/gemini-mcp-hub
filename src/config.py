import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"


def load_config() -> dict:
    if CONFIG_PATH.exists():
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if not config.get("allowed_roots"):
            raise ValueError("config.json: allowed_roots must not be empty")
        if not 1 <= int(config.get("port", 8765)) <= 65535:
            raise ValueError("config.json: port must be between 1 and 65535")
        for alias, host in config.get("ssh_hosts", {}).items():
            if not isinstance(host, dict) or not isinstance(host.get("argv"), list) or not host["argv"] or not all(isinstance(x, str) and x for x in host["argv"]):
                raise ValueError(f"ssh_hosts.{alias}: expected an object with a non-empty argv list")
            if host.get("kind") not in {"ssh", "powershell_script"}:
                raise ValueError(f"ssh_hosts.{alias}: kind must be ssh or powershell_script")
        return config
    return {
        "port": 8765,
        "auth_token": os.environ.get("MCP_AUTH_TOKEN", ""),
        "allowed_roots": [str(BASE_DIR)],
        "ssh_hosts": {},
    }


CONFIG = load_config()
PORT = int(CONFIG.get("port", 8765))
AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN") or CONFIG.get("auth_token", "")
ALLOWED_ROOTS = [Path(p).resolve() for p in CONFIG.get("allowed_roots", [])]
SSH_HOSTS: dict[str, dict] = CONFIG.get("ssh_hosts", {})
SEARCH_EXCLUDE_DIRS = set(CONFIG.get('search_exclude_dirs', []))
SEARCH_EXCLUDE_PATHS = [Path(p).resolve() for p in CONFIG.get('search_exclude_paths', [])]
SEARCH_TIME_LIMIT = min(30.0, max(1.0, float(CONFIG.get('search_time_limit_seconds', 8))))
SEARCH_FILE_LIMIT = min(100000, max(100, int(CONFIG.get('search_file_limit', 10000))))

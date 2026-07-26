"""Load and validate config.json from the project root."""
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
DB_PATH = ROOT / "pmq.db"
KILL_FILE = ROOT / "KILL"
LOG_DIR = ROOT / "logs"


def load() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if cfg.get("mode") not in ("paper", "live"):
        raise ValueError(f"config mode must be 'paper' or 'live', got {cfg.get('mode')!r}")
    return cfg


def live_trading_armed(cfg: dict) -> bool:
    """Live trading requires mode=live AND an explicit acknowledgement env var.

    This is a deliberate two-key safety interlock; do not weaken it.
    """
    if cfg.get("mode") != "live":
        return False
    ack_env = cfg["live"]["require_ack_env"]
    return os.environ.get(ack_env, "").lower() == "yes"

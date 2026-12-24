import json
import sys
import tempfile
from pathlib import Path

PREFS_FILE = Path(tempfile.gettempdir()) / "clipsync_prefs.json"


def _load_prefs() -> dict:
    try:
        data = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"send": True, "receive": True}


def _save_prefs(prefs: dict) -> None:
    PREFS_FILE.write_text(json.dumps(prefs), encoding="utf-8")


def is_receive_enabled() -> bool:
    return bool(_load_prefs().get("receive", True))


def set_receive_enabled(enabled: bool) -> bool:
    prefs = _load_prefs()
    prefs["receive"] = bool(enabled)
    _save_prefs(prefs)
    return prefs["receive"]


def toggle_receive() -> bool:
    return set_receive_enabled(not is_receive_enabled())


def main() -> None:
    cmd = sys.argv[1].strip().lower() if len(sys.argv) > 1 else "toggle"
    if cmd in ("on", "1", "true", "enable"):
        state = set_receive_enabled(True)
    elif cmd in ("off", "0", "false", "disable"):
        state = set_receive_enabled(False)
    elif cmd == "status":
        state = is_receive_enabled()
    else:
        state = toggle_receive()
    label = "ON (receiving enabled)" if state else "OFF (receiving disabled for this device)"
    print(f"Receive: {label}")


if __name__ == "__main__":
    main()

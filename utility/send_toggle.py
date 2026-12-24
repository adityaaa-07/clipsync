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


def is_send_enabled() -> bool:
    return bool(_load_prefs().get("send", True))


def set_send_enabled(enabled: bool) -> bool:
    prefs = _load_prefs()
    prefs["send"] = bool(enabled)
    _save_prefs(prefs)
    return prefs["send"]


def toggle_send() -> bool:
    return set_send_enabled(not is_send_enabled())


def main() -> None:
    cmd = sys.argv[1].strip().lower() if len(sys.argv) > 1 else "toggle"
    if cmd in ("on", "1", "true", "enable"):
        state = set_send_enabled(True)
    elif cmd in ("off", "0", "false", "disable"):
        state = set_send_enabled(False)
    elif cmd == "status":
        state = is_send_enabled()
    else:
        state = toggle_send()
    label = "ON (sending enabled)" if state else "OFF (sending disabled for this device)"
    print(f"Send: {label}")


if __name__ == "__main__":
    main()

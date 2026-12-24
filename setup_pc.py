import sys
import winreg
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CLIENT_FILE = BASE_DIR / "client.py"
PYTHONW = Path(sys.executable).with_name("pythonw.exe")
LAUNCHER = str(PYTHONW if PYTHONW.exists() else Path(sys.executable))
COMMAND = f'"{LAUNCHER}" "{CLIENT_FILE}" "%1"'

with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\clipsync") as key:
    winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:ClipSync Protocol")
    winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")

with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\clipsync\shell\open\command") as key:
    winreg.SetValueEx(key, "", 0, winreg.REG_SZ, COMMAND)

print("ClipSync auto-launcher installed!")
print(f"Registered: clipsync:// -> {COMMAND}")

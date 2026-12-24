import asyncio
import base64
import ctypes
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import winreg
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DEFAULT_SITE = "https://clipsync-six-psi.vercel.app"
MAX_DIM = 1400
MAX_PNG_BYTES = 1_200_000
MAX_WS_BYTES = 4 * 1024 * 1024
PID_FILE = Path(tempfile.gettempdir()) / "clipsync_client.pid"
LOG_FILE = Path(tempfile.gettempdir()) / "clipsync_client.log"
PREFS_FILE = Path(tempfile.gettempdir()) / "clipsync_prefs.json"
LOCK = threading.Lock()


def log(msg: str) -> None:
    if sys.stdout is not None:
        print(msg, flush=True)
    else:
        try:
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass


def ensure_packages() -> None:
    needed = [
        ("websockets", "websockets"),
        ("pyperclip", "pyperclip"),
        ("PIL", "Pillow"),
    ]
    if sys.platform == "win32":
        needed.append(("win32clipboard", "pywin32"))
    missing = []
    for mod, pkg in needed:
        try:
            __import__(mod)
        except ImportError:
            missing.append(pkg)
    if missing:
        log(f"Installing missing packages: {', '.join(missing)} ...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", *missing])


def register_protocol() -> None:
    if sys.platform != "win32":
        return
    script = Path(__file__).resolve()
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    launcher = str(pythonw if pythonw.exists() else Path(sys.executable))
    cmd = f'"{launcher}" "{script}" "%1"'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\clipsync") as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "URL:ClipSync Protocol")
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\clipsync\shell\open\command") as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, cmd)
    log(f"Registered clipsync:// -> {cmd}")


def load_prefs() -> dict:
    try:
        data = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"send": True, "receive": True}


def save_prefs(prefs: dict) -> None:
    PREFS_FILE.write_text(json.dumps(prefs), encoding="utf-8")


def stop_previous() -> None:
    if not PID_FILE.exists():
        return
    try:
        old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        if old_pid != os.getpid():
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/PID", str(old_pid), "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                os.kill(old_pid, signal.SIGTERM)
    except Exception:
        pass


def parse_target(raw_url: str, raw_room: str = "") -> tuple[str, str]:
    value = raw_url.strip()
    if value.lower().startswith("clipsync://"):
        rest = value[len("clipsync://"):].strip("/")
        if rest.lower() == "stop":
            return "stop", ""
        if rest.lower().startswith("prefs"):
            return "prefs", rest
        value = "https://" + rest
    elif "://" not in value:
        value = "https://" + value
    parsed = urlparse(value)
    scheme = "ws" if parsed.scheme == "http" else "wss"
    path_room = parsed.path.strip("/").split("/")[0] if parsed.path.strip("/") else ""
    room = "".join(ch for ch in (raw_room or path_room).upper() if ch.isalnum())
    return f"{scheme}://{parsed.netloc}/ws/room/{room}", room


def apply_prefs_uri(rest: str) -> None:
    params = parse_qs(urlparse("clipsync://" + rest).query)
    prefs = load_prefs()
    if "send" in params:
        prefs["send"] = params["send"][0] in ("1", "true", "on")
    if "recv" in params:
        prefs["receive"] = params["recv"][0] in ("1", "true", "on")
    save_prefs(prefs)
    log(f"[PREFS] Send={'ON' if prefs['send'] else 'OFF'} Receive={'ON' if prefs['receive'] else 'OFF'}")


def get_seq() -> int | None:
    user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
    return int(user32.GetClipboardSequenceNumber()) if user32 else None


def norm(text: str) -> str:
    return text.replace("\r\n", "\n").rstrip("\x00")


def img_hash(img) -> str:
    return hashlib.sha256(img.convert("RGB").tobytes()).hexdigest()


def img_to_url(img) -> tuple[str, str]:
    rgb = img.convert("RGB")
    if max(rgb.width, rgb.height) > MAX_DIM:
        scale = MAX_DIM / max(rgb.width, rgb.height)
        rgb = rgb.resize((int(rgb.width * scale), int(rgb.height * scale)))
    png_buf = io.BytesIO()
    rgb.save(png_buf, format="PNG")
    raw = png_buf.getvalue()
    if len(raw) <= MAX_PNG_BYTES:
        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii"), "screenshot.png"
    jpg_buf = io.BytesIO()
    rgb.save(jpg_buf, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(jpg_buf.getvalue()).decode("ascii"), "screenshot.jpg"


def main() -> None:
    args = sys.argv[1:]
    if args and args[0].lower() == "--install":
        ensure_packages()
        register_protocol()
        log("Setup complete! Click 'Sync PC' inside any room on the website.")
        return

    ensure_packages()
    import pyperclip
    import websockets
    from PIL import Image, ImageGrab
    win32 = __import__("win32clipboard") if sys.platform == "win32" else None
    png_fmt = win32.RegisterClipboardFormat("PNG") if win32 else None

    def read_clip() -> tuple[str, object, str]:
        with LOCK:
            try:
                text = norm(pyperclip.paste() or "")
                if text:
                    return "text", text, ""
            except Exception:
                pass
            if win32 and png_fmt:
                try:
                    win32.OpenClipboard()
                    try:
                        if win32.IsClipboardFormatAvailable(png_fmt):
                            raw = win32.GetClipboardData(png_fmt)
                            if raw:
                                im = Image.open(io.BytesIO(bytes(raw)))
                                im.load()
                                return "image", im, img_hash(im)
                    finally:
                        win32.CloseClipboard()
                except Exception:
                    pass
            try:
                im = ImageGrab.grabclipboard()
                if isinstance(im, Image.Image):
                    return "image", im, img_hash(im)
            except Exception:
                pass
        return "empty", "", ""

    def write_img(im) -> None:
        if not win32:
            return
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="BMP")
        with LOCK:
            win32.OpenClipboard()
            try:
                win32.EmptyClipboard()
                win32.SetClipboardData(win32.CF_DIB, buf.getvalue()[14:])
            finally:
                win32.CloseClipboard()

    def apply_item(item: dict, state: dict) -> None:
        if not load_prefs().get("receive", True):
            return log("[PAUSED] Receive is OFF for this device.")
        try:
            if item.get("kind") == "image":
                im = Image.open(io.BytesIO(base64.b64decode(item["data"].split(",", 1)[1])))
                im.load()
                h = img_hash(im)
                if h == state["hash"]:
                    return
                state["hash"], state["text"] = h, ""
                write_img(im)
                state["seq"] = get_seq()
                log(f"[COPIED IMAGE] {item.get('name', 'photo.png')}")
            else:
                text = norm(str(item.get("text", "")))
                if not text or text == state["text"]:
                    return
                state["text"], state["hash"] = text, ""
                with LOCK:
                    pyperclip.copy(text)
                state["seq"] = get_seq()
                log(f"[COPIED TEXT] {text[:60]}")
        except Exception as exc:
            log(f"[CLIPBOARD ERROR] {exc}")

    raw_url = args[0] if args else (input(f"Room URL (default {DEFAULT_SITE}): ").strip() if sys.stdin else "")
    if not raw_url:
        raw_url = DEFAULT_SITE
    ws_url, room = parse_target(raw_url, args[1] if len(args) > 1 else "")
    if ws_url == "prefs":
        return apply_prefs_uri(room)
    stop_previous()
    if ws_url == "stop":
        PID_FILE.unlink(missing_ok=True)
        return log("Stopped ClipSync PC client.")
    if not room:
        if sys.stdin is None:
            return log("No room code provided.")
        ws_url, room = parse_target(raw_url, input("Room code: ").strip())
    if not args:
        register_protocol()

    async def run() -> None:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        kind, val, h = read_clip()
        state = {"seq": get_seq(), "text": val if kind == "text" else "", "hash": h if kind == "image" else ""}
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        if sys.stdin is not None:
            def stdin_loop() -> None:
                while not stop.is_set():
                    try:
                        c = input().strip().lower()
                        if c == "logout":
                            loop.call_soon_threadsafe(stop.set)
                            return
                        prefs = load_prefs()
                        if c in ("send on", "send off"):
                            prefs["send"] = c.endswith("on")
                            save_prefs(prefs)
                            log(f"[PREFS] Send={'ON' if prefs['send'] else 'OFF'}")
                        elif c in ("recv on", "recv off"):
                            prefs["receive"] = c.endswith("on")
                            save_prefs(prefs)
                            log(f"[PREFS] Receive={'ON' if prefs['receive'] else 'OFF'}")
                    except Exception:
                        return
            threading.Thread(target=stdin_loop, daemon=True).start()

        async def watcher(ws) -> None:
            while True:
                await asyncio.sleep(0.15)
                seq = get_seq()
                if seq is not None and seq == state["seq"]:
                    continue
                await asyncio.sleep(0.1)
                k, v, nh = await loop.run_in_executor(None, read_clip)
                if k == "empty":
                    continue
                state["seq"] = get_seq()
                if k == "image" and nh != state["hash"]:
                    if not load_prefs().get("send", True):
                        log("[PAUSED] Send is OFF (skipped image).")
                        continue
                    state["hash"], state["text"] = nh, ""
                    url, name = await loop.run_in_executor(None, img_to_url, v)
                    await ws.send(json.dumps({"type": "image", "data": url, "name": name}))
                    log(f"[SENT IMAGE] {name}")
                elif k == "text" and v != state["text"]:
                    if not load_prefs().get("send", True):
                        log("[PAUSED] Send is OFF (skipped text).")
                        continue
                    state["text"], state["hash"] = v, ""
                    await ws.send(json.dumps({"type": "clip", "text": v}))
                    log(f"[SENT TEXT] {v[:60]}")

        async def listener(ws) -> None:
            async for raw in ws:
                data = json.loads(raw)
                t = data.get("type")
                if t in ("init", "presence"):
                    log(f"[ROOM] Devices online: {data.get('devices', 1)}")
                    if t == "init" and data.get("history"):
                        await loop.run_in_executor(None, apply_item, data["history"][0], state)
                elif t == "clip":
                    await loop.run_in_executor(None, apply_item, data, state)
                elif t == "error":
                    log(f"[SERVER ERROR] {data.get('message', '')}")
                elif t == "clear":
                    state["text"], state["hash"] = "", ""

        log(f"Connecting to {ws_url}")
        try:
            while not stop.is_set():
                try:
                    async with websockets.connect(
                        ws_url,
                        max_size=MAX_WS_BYTES,
                        ping_interval=20,
                        ping_timeout=20,
                    ) as ws:
                        log(f"Connected to room {room}. Type 'logout' to leave.")
                        tasks = [
                            asyncio.create_task(watcher(ws)),
                            asyncio.create_task(listener(ws)),
                            asyncio.create_task(stop.wait()),
                        ]
                        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        if stop.is_set():
                            await ws.close()
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                except Exception as exc:
                    if not stop.is_set():
                        log(f"[RECONNECT] {exc}")
                        await asyncio.sleep(2)
        finally:
            if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_FILE.unlink(missing_ok=True)

    asyncio.run(run())


if __name__ == "__main__":
    main()

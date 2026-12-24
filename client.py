import asyncio, base64, ctypes, hashlib, io, json, os, signal, subprocess, sys, tempfile, threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import pyperclip, websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))
from utility.receive_toggle import is_receive_enabled, set_receive_enabled
from utility.send_toggle import is_send_enabled, set_send_enabled

try:
    from PIL import Image, ImageGrab
except ImportError:
    Image = ImageGrab = None
try:
    import win32clipboard
except ImportError:
    win32clipboard = None

LOCK = threading.Lock()
MAX_DIM = 1400
PID_FILE = Path(tempfile.gettempdir()) / "clipsync_client.pid"
LOG_FILE = Path(tempfile.gettempdir()) / "clipsync_client.log"


def log(msg: str) -> None:
    if sys.stdout is not None:
        print(msg, flush=True)
    else:
        try:
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass


def stop_previous() -> None:
    if not PID_FILE.exists():
        return
    try:
        old_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        if old_pid != os.getpid():
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(old_pid), "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
    return f"{scheme}://{parsed.netloc}/ws/room/{room}?role=pc", room


def apply_prefs_uri(rest: str) -> None:
    params = parse_qs(urlparse("clipsync://" + rest).query)
    if "send" in params:
        set_send_enabled(params["send"][0] in ("1", "true", "on"))
    if "recv" in params:
        set_receive_enabled(params["recv"][0] in ("1", "true", "on"))
    log(f"[PREFS] Send={'ON' if is_send_enabled() else 'OFF'} Receive={'ON' if is_receive_enabled() else 'OFF'}")


def get_seq() -> int | None:
    user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
    return int(user32.GetClipboardSequenceNumber()) if user32 else None


def norm(text: str) -> str:
    return text.replace("\r\n", "\n").rstrip("\x00")


def img_hash(img) -> str:
    return hashlib.sha256(img.convert("RGB").tobytes()).hexdigest()


def img_to_url(img) -> str:
    rgb = img.convert("RGB")
    if max(rgb.width, rgb.height) > MAX_DIM:
        scale = MAX_DIM / max(rgb.width, rgb.height)
        rgb = rgb.resize((int(rgb.width * scale), int(rgb.height * scale)))
    buf = io.BytesIO()
    rgb.save(buf, format="PNG")
    raw = buf.getvalue()
    if len(raw) <= 1_200_000:
        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    jbuf = io.BytesIO()
    rgb.save(jbuf, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(jbuf.getvalue()).decode("ascii")


def read_clipboard() -> tuple[str, object, str]:
    with LOCK:
        try:
            text = norm(pyperclip.paste() or "")
            if text:
                return "text", text, ""
        except Exception:
            pass
        if ImageGrab and Image:
            try:
                img = ImageGrab.grabclipboard()
                if isinstance(img, Image.Image):
                    return "image", img, img_hash(img)
            except Exception:
                pass
    return "empty", "", ""


def write_image(img) -> None:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="BMP")
    with LOCK:
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_DIB, buf.getvalue()[14:])
        finally:
            win32clipboard.CloseClipboard()


def apply_item(item: dict, state: dict) -> None:
    if not is_receive_enabled():
        return log("[PAUSED] Receive is OFF for this device.",)
    try:
        if item.get("kind") == "image":
            if not (Image and win32clipboard):
                return
            img = Image.open(io.BytesIO(base64.b64decode(item["data"].split(",", 1)[1])))
            img.load()
            h = img_hash(img)
            if h == state["hash"]:
                return
            write_image(img)
            state["hash"], state["text"], state["seq"] = h, "", get_seq()
            log(f"[COPIED IMAGE] {item.get('name', 'photo.png')}")
        else:
            text = norm(str(item.get("text", "")))
            if not text or text == state["text"]:
                return
            with LOCK:
                pyperclip.copy(text)
            state["text"], state["hash"], state["seq"] = text, "", get_seq()
            log(f"[COPIED TEXT] {text[:60]}")
    except Exception as exc:
        log(f"[CLIPBOARD ERROR] {exc}")


async def watch_clipboard(ws, state: dict) -> None:
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(0.15)
        seq = get_seq()
        if seq is not None and seq == state["seq"]:
            continue
        await asyncio.sleep(0.08)
        kind, value, h = await loop.run_in_executor(None, read_clipboard)
        if kind == "empty":
            continue
        new_seq = get_seq()
        if kind == "image" and h != state["hash"]:
            if not is_send_enabled():
                state["seq"] = new_seq
                log("[PAUSED] Send is OFF (skipped image).")
                continue
            url = await loop.run_in_executor(None, img_to_url, value)
            await ws.send(json.dumps({"type": "image", "data": url, "name": "screenshot.png"}))
            state["hash"], state["text"], state["seq"] = h, "", new_seq
            log("[SENT IMAGE] screenshot.png")
        elif kind == "text" and value != state["text"]:
            if not is_send_enabled():
                state["seq"] = new_seq
                log("[PAUSED] Send is OFF (skipped text).")
                continue
            await ws.send(json.dumps({"type": "clip", "text": value}))
            state["text"], state["hash"], state["seq"] = value, "", new_seq
            log(f"[SENT TEXT] {value[:60]}")
        else:
            state["seq"] = new_seq


async def listen_updates(ws, state: dict) -> None:
    loop = asyncio.get_running_loop()
    async for raw in ws:
        data = json.loads(raw)
        kind = data.get("type")
        if kind in ("init", "presence"):
            log(f"[ROOM] Devices online: {data.get('devices', 1)}")
            if kind == "init" and data.get("history"):
                await loop.run_in_executor(None, apply_item, data["history"][0], state)
        elif kind == "clip":
            await loop.run_in_executor(None, apply_item, data, state)
        elif kind == "error":
            log(f"[SERVER ERROR] {data.get('message', '')}")
        elif kind == "clear":
            state["text"], state["hash"] = "", ""


def start_logout(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    if sys.stdin is None:
        return
    def reader() -> None:
        while not stop.is_set():
            try:
                cmd = input().strip().lower()
                if cmd == "logout":
                    loop.call_soon_threadsafe(stop.set)
                    return
                if cmd in ("send on", "send off"):
                    log(f"[PREFS] Send={'ON' if set_send_enabled(cmd.endswith('on')) else 'OFF'}")
                elif cmd in ("recv on", "recv off"):
                    log(f"[PREFS] Receive={'ON' if set_receive_enabled(cmd.endswith('on')) else 'OFF'}")
            except Exception:
                return
    threading.Thread(target=reader, daemon=True).start()


async def main() -> None:
    raw_url = sys.argv[1] if len(sys.argv) > 1 else (input("Site URL: ") if sys.stdin else "")
    if not raw_url:
        return
    ws_url, room = parse_target(raw_url, sys.argv[2] if len(sys.argv) > 2 else "")
    if ws_url == "prefs":
        return apply_prefs_uri(room)
    stop_previous()
    if ws_url == "stop":
        PID_FILE.unlink(missing_ok=True)
        return log("Stopped ClipSync PC client.")
    if not room:
        if sys.stdin is None:
            return log("No room code provided.")
        ws_url, room = parse_target(raw_url, input("Room code: "))
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    kind, value, h = read_clipboard()
    state = {"seq": get_seq(), "text": value if kind == "text" else "", "hash": h if kind == "image" else ""}
    stop = asyncio.Event()
    start_logout(asyncio.get_running_loop(), stop)
    log(f"Connecting to {ws_url}")
    try:
        while not stop.is_set():
            try:
                async with websockets.connect(ws_url, max_size=4 * 1024 * 1024, ping_interval=30, ping_timeout=60) as ws:
                    log(f"Connected to room {room}.")
                    async def heartbeat() -> None:
                        while True:
                            await asyncio.sleep(20)
                            await ws.send(json.dumps({"type": "ping"}))
                    tasks = [asyncio.create_task(heartbeat()), asyncio.create_task(watch_clipboard(ws, state)), asyncio.create_task(listen_updates(ws, state)), asyncio.create_task(stop.wait())]
                    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    if stop.is_set():
                        await ws.close()
                    for t in pending:
                        t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
            except Exception as exc:
                if not stop.is_set():
                    log(f"[RECONNECT] {exc}")
                    await asyncio.sleep(2)
    finally:
        if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            PID_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())

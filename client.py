import asyncio, base64, ctypes, hashlib, io, json, sys, threading
from urllib.parse import urlparse
import pyperclip, websockets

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


def parse_target(raw_url: str, raw_room: str = "") -> tuple[str, str]:
    value = raw_url.strip() if "://" in raw_url else "https://" + raw_url.strip()
    parsed = urlparse(value)
    scheme = "ws" if parsed.scheme == "http" else "wss"
    path_room = parsed.path.strip("/").split("/")[0] if parsed.path.strip("/") else ""
    room = "".join(ch for ch in (raw_room or path_room).upper() if ch.isalnum())
    return f"{scheme}://{parsed.netloc}/ws/room/{room}", room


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
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def url_to_img(data_url: str):
    img = Image.open(io.BytesIO(base64.b64decode(data_url.split(",", 1)[1])))
    img.load()
    return img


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
    try:
        if item.get("kind") == "image":
            if not (Image and win32clipboard):
                return print("[IMAGE] Install Pillow and pywin32 for PC image copy.", flush=True)
            img = url_to_img(item["data"])
            h = img_hash(img)
            if h == state["hash"]:
                return
            write_image(img)
            state["hash"], state["text"], state["seq"] = h, "", get_seq()
            print(f"[COPIED IMAGE] {item.get('name', 'photo.png')}", flush=True)
        else:
            text = norm(str(item.get("text", "")))
            if not text or text == state["text"]:
                return
            with LOCK:
                pyperclip.copy(text)
            state["text"], state["hash"], state["seq"] = text, "", get_seq()
            print(f"[COPIED TEXT] {text[:60]}", flush=True)
    except Exception as exc:
        print(f"[CLIPBOARD ERROR] {exc}", flush=True)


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
        state["seq"] = get_seq()
        if kind == "image" and h != state["hash"]:
            state["hash"], state["text"] = h, ""
            url = await loop.run_in_executor(None, img_to_url, value)
            await ws.send(json.dumps({"type": "image", "data": url, "name": "screenshot.png"}))
            print("[SENT IMAGE] screenshot.png", flush=True)
        elif kind == "text" and value != state["text"]:
            state["text"], state["hash"] = value, ""
            await ws.send(json.dumps({"type": "clip", "text": value}))
            print(f"[SENT TEXT] {value[:60]}", flush=True)


async def listen_updates(ws, state: dict) -> None:
    loop = asyncio.get_running_loop()
    async for raw in ws:
        data = json.loads(raw)
        kind = data.get("type")
        if kind in ("init", "presence"):
            print(f"[ROOM] Devices online: {data.get('devices', 1)}", flush=True)
            if kind == "init" and data.get("history"):
                await loop.run_in_executor(None, apply_item, data["history"][0], state)
        elif kind == "clip":
            await loop.run_in_executor(None, apply_item, data, state)
        elif kind == "clear":
            state["text"], state["hash"] = "", ""
            print("[ROOM] Cleared", flush=True)


def start_logout(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    def reader() -> None:
        while not stop.is_set():
            try:
                if input().strip().lower() == "logout":
                    loop.call_soon_threadsafe(stop.set)
                    return
            except EOFError:
                return
    threading.Thread(target=reader, daemon=True).start()


async def main() -> None:
    raw_url = sys.argv[1] if len(sys.argv) > 1 else input("Site URL (or full room URL): ")
    ws_url, room = parse_target(raw_url, sys.argv[2] if len(sys.argv) > 2 else "")
    if not room:
        ws_url, room = parse_target(raw_url, input("Room code: "))
    kind, value, h = read_clipboard()
    state = {"seq": get_seq(), "text": value if kind == "text" else "", "hash": h if kind == "image" else ""}
    stop = asyncio.Event()
    start_logout(asyncio.get_running_loop(), stop)
    print(f"Connecting to {ws_url}", flush=True)
    while not stop.is_set():
        try:
            async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as ws:
                print(f"Connected to room {room}. Type 'logout' to leave.", flush=True)
                tasks = [asyncio.create_task(watch_clipboard(ws, state)), asyncio.create_task(listen_updates(ws, state)), asyncio.create_task(stop.wait())]
                _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if stop.is_set():
                    await ws.close()
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except Exception as exc:
            if not stop.is_set():
                print(f"[RECONNECT] {exc}", flush=True)
                await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())

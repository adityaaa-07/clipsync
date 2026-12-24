import asyncio
import base64
import ctypes
import hashlib
import io
import json
import sys
import threading

import pyperclip
import websockets

try:
    from PIL import Image, ImageGrab
except ImportError:
    Image = None
    ImageGrab = None

try:
    import win32clipboard
except ImportError:
    win32clipboard = None

LOCK = threading.Lock()
MAX_DIM = 1400


def normalize_host(raw: str) -> str:
    return raw.strip().removeprefix("https://").removeprefix("http://").rstrip("/")


def get_seq() -> int | None:
    user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
    return int(user32.GetClipboardSequenceNumber()) if user32 else None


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
    raw = base64.b64decode(data_url.split(",", 1)[1])
    img = Image.open(io.BytesIO(raw))
    img.load()
    return img


def read_clipboard() -> tuple[str, object, str]:
    with LOCK:
        try:
            text = (pyperclip.paste() or "").rstrip("\x00")
            if text:
                return "text", text, ""
        except Exception:
            pass
        if ImageGrab is not None and Image is not None:
            try:
                img = ImageGrab.grabclipboard()
                if isinstance(img, Image.Image):
                    return "image", img, img_hash(img)
            except Exception:
                pass
    return "empty", "", ""


def write_text(text: str) -> None:
    with LOCK:
        pyperclip.copy(text)


def write_image(img) -> None:
    if win32clipboard is None:
        return
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="BMP")
    dib = buf.getvalue()[14:]
    with LOCK:
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib)
        finally:
            win32clipboard.CloseClipboard()


def apply_item(item: dict, state: dict) -> None:
    if item.get("kind") == "image":
        if Image is None or win32clipboard is None:
            return
        img = url_to_img(item["data"])
        h = img_hash(img)
        if h == state["hash"]:
            return
        state["hash"], state["text"] = h, ""
        write_image(img)
        state["seq"] = get_seq()
        print(f"[COPIED IMAGE] {item.get('name', 'photo.png')}")
    else:
        text = str(item.get("text", ""))
        if not text or text == state["text"]:
            return
        state["text"], state["hash"] = text, ""
        write_text(text)
        state["seq"] = get_seq()
        print(f"[COPIED TEXT] {text[:50]}")


async def watch_clipboard(ws, state: dict) -> None:
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(0.15)
        seq = get_seq()
        if seq is not None and seq == state["seq"]:
            continue
        await asyncio.sleep(0.1)
        kind, value, h = await loop.run_in_executor(None, read_clipboard)
        if kind == "empty":
            continue
        state["seq"] = get_seq()
        if kind == "image" and h != state["hash"]:
            state["hash"], state["text"] = h, ""
            url = await loop.run_in_executor(None, img_to_url, value)
            await ws.send(json.dumps({"type": "image", "data": url, "name": "screenshot.png"}))
            print("[SENT IMAGE] screenshot.png")
        elif kind == "text" and value != state["text"]:
            state["text"], state["hash"] = value, ""
            await ws.send(json.dumps({"type": "clip", "text": value}))
            print(f"[SENT TEXT] {value[:50]}")


async def listen_updates(ws, state: dict) -> None:
    loop = asyncio.get_running_loop()
    async for raw in ws:
        data = json.loads(raw)
        kind = data.get("type")
        if kind == "init":
            print(f"[ROOM] Devices online: {data.get('devices', 1)}")
            if data.get("history"):
                await loop.run_in_executor(None, apply_item, data["history"][0], state)
        elif kind == "presence":
            print(f"[ROOM] Devices online: {data.get('devices', 1)}")
        elif kind == "clip":
            await loop.run_in_executor(None, apply_item, data, state)
        elif kind == "clear":
            state["text"], state["hash"] = "", ""
            print("[ROOM] Cleared")


def start_logout_thread(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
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
    raw_host = sys.argv[1] if len(sys.argv) > 1 else input("Vercel app URL: ")
    raw_room = sys.argv[2] if len(sys.argv) > 2 else input("Room code: ")
    host = normalize_host(raw_host)
    room = "".join(ch for ch in raw_room.upper() if ch.isalnum())
    ws_url = f"wss://{host}/ws/room/{room}"
    kind, value, h = read_clipboard()
    state = {"seq": get_seq(), "text": value if kind == "text" else "", "hash": h if kind == "image" else ""}
    stop = asyncio.Event()
    start_logout_thread(asyncio.get_running_loop(), stop)

    while not stop.is_set():
        try:
            async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as ws:
                print(f"Connected to {ws_url}. Type 'logout' to leave.")
                tasks = [
                    asyncio.create_task(watch_clipboard(ws, state)),
                    asyncio.create_task(listen_updates(ws, state)),
                    asyncio.create_task(stop.wait()),
                ]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if stop.is_set():
                    await ws.close()
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        except Exception as exc:
            if not stop.is_set():
                print(f"Reconnecting ({exc})...")
                await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())

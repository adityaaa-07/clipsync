import asyncio, base64, ctypes, hashlib, io, json, os, subprocess, sys, tempfile, threading, winreg
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PID_FILE = Path(tempfile.gettempdir()) / "clipsync_client.pid"
LOG_FILE = Path(tempfile.gettempdir()) / "clipsync_client.log"
PREFS_FILE = Path(tempfile.gettempdir()) / "clipsync_prefs.json"
LOCK = threading.Lock()
def log(msg: str) -> None:
    if sys.stdout: print(msg, flush=True); return
    with LOG_FILE.open("a", encoding="utf-8") as f: f.write(msg + "\n")
def _can_import(mod: str) -> bool:
    try: __import__(mod); return True
    except ImportError: return False
def setup_once() -> None:
    pkgs = [("websockets", "websockets"), ("pyperclip", "pyperclip"), ("PIL", "Pillow")] + ([("win32clipboard", "pywin32")] if sys.platform == "win32" else [])
    missing = [pkg for mod, pkg in pkgs if not _can_import(mod)]
    if missing: subprocess.check_call([sys.executable, "-m", "pip", "install", *missing])
    if sys.platform == "win32":
        pyw = Path(sys.executable).with_name("pythonw.exe")
        cmd = f'"{pyw if pyw.exists() else Path(sys.executable)}" "{Path(__file__).resolve()}" "%1"'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\clipsync") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:ClipSync Protocol")
            winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\clipsync\shell\open\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
def prefs() -> dict:
    try: return json.loads(PREFS_FILE.read_text(encoding="utf-8"))
    except Exception: return {"send": True, "receive": True}
def stop_old() -> None:
    try:
        old = int(PID_FILE.read_text(encoding="utf-8").strip())
        if old != os.getpid(): subprocess.run(["taskkill", "/PID", str(old), "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception: pass


def parse_uri(raw: str) -> tuple[str, str]:
    rest = raw.strip()
    if rest.lower().startswith("clipsync://"):
        rest = rest[11:].strip("/")
        if rest.lower() == "stop":
            return "stop", ""
        if rest.lower().startswith("prefs"):
            return "prefs", rest
        rest = "https://" + rest
    elif "://" not in rest:
        rest = "https://" + rest
    u = urlparse(rest)
    scheme = "ws" if u.scheme == "http" else "wss"
    room = "".join(c for c in (u.path.strip("/").split("/")[0] if u.path.strip("/") else "").upper() if c.isalnum())
    return f"{scheme}://{u.netloc}/ws/room/{room}", room


def get_seq() -> int:
    return int(ctypes.windll.user32.GetClipboardSequenceNumber()) if sys.platform == "win32" else 0


def norm(text: str) -> str:
    return text.replace("\r\n", "\n").rstrip("\x00")


def img_hash(img) -> str:
    return hashlib.sha256(img.convert("RGB").tobytes()).hexdigest()


def img_to_url(img) -> tuple[str, str]:
    rgb = img.convert("RGB")
    if max(rgb.width, rgb.height) > 1400:
        s = 1400 / max(rgb.width, rgb.height)
        rgb = rgb.resize((int(rgb.width * s), int(rgb.height * s)))
    buf = io.BytesIO()
    rgb.save(buf, format="PNG")
    if len(buf.getvalue()) <= 1_200_000:
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii"), "screenshot.png"
    jbuf = io.BytesIO()
    rgb.save(jbuf, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(jbuf.getvalue()).decode("ascii"), "screenshot.jpg"


async def run_sync(ws_url: str, room: str) -> None:
    import pyperclip, websockets
    from PIL import Image, ImageGrab
    win32 = __import__("win32clipboard") if sys.platform == "win32" else None
    png_fmt = win32.RegisterClipboardFormat("PNG") if win32 else None

    def read_clip() -> tuple[str, object, str]:
        with LOCK:
            try:
                t = norm(pyperclip.paste() or "")
                if t:
                    return "text", t, ""
            except Exception:
                pass
            if win32 and png_fmt:
                try:
                    win32.OpenClipboard()
                    try:
                        if win32.IsClipboardFormatAvailable(png_fmt):
                            im = Image.open(io.BytesIO(bytes(win32.GetClipboardData(png_fmt))))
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

    def apply_item(item: dict, state: dict) -> None:
        if not prefs().get("receive", True):
            return
        try:
            if item.get("kind") == "image" and win32:
                im = Image.open(io.BytesIO(base64.b64decode(item["data"].split(",", 1)[1])))
                im.load()
                h = img_hash(im)
                if h == state["hash"]:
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
                state["hash"], state["text"], state["seq"] = h, "", get_seq()
            else:
                text = norm(str(item.get("text", "")))
                if not text or text == state["text"]:
                    return
                with LOCK:
                    pyperclip.copy(text)
                state["text"], state["hash"], state["seq"] = text, "", get_seq()
        except Exception as exc:
            log(f"[ERROR] {exc}")

    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    k, v, h = read_clip()
    state = {"seq": get_seq(), "text": v if k == "text" else "", "hash": h if k == "image" else ""}
    loop = asyncio.get_running_loop()
    try:
        while True:
            try:
                async with websockets.connect(ws_url, max_size=4 * 1024 * 1024, ping_interval=30, ping_timeout=60) as ws:
                    log(f"Connected to {room}")
                    async def watch() -> None:
                        while True:
                            await asyncio.sleep(0.15)
                            if sys.platform == "win32" and get_seq() == state["seq"]: continue
                            await asyncio.sleep(0.08)
                            ck, cv, ch = await loop.run_in_executor(None, read_clip)
                            if ck == "empty": continue
                            new_seq = get_seq()
                            if ck == "image" and ch != state["hash"] and prefs().get("send", True):
                                url, name = await loop.run_in_executor(None, img_to_url, cv)
                                await ws.send(json.dumps({"type": "image", "data": url, "name": name}))
                                state["hash"], state["text"], state["seq"] = ch, "", new_seq
                                log(f"[SENT IMAGE] {name}")
                            elif ck == "text" and cv != state["text"] and prefs().get("send", True):
                                await ws.send(json.dumps({"type": "clip", "text": cv}))
                                state["text"], state["hash"], state["seq"] = cv, "", new_seq
                                log(f"[SENT TEXT] {cv[:50]}")
                            else:
                                state["seq"] = new_seq
                    async def listen() -> None:
                        async for raw in ws:
                            d = json.loads(raw)
                            if d.get("type") == "init" and d.get("history"): await loop.run_in_executor(None, apply_item, d["history"][0], state)
                            elif d.get("type") == "clip": await loop.run_in_executor(None, apply_item, d, state)
                            elif d.get("type") == "clear": state["text"], state["hash"] = "", ""
                    _, pending = await asyncio.wait([asyncio.create_task(watch()), asyncio.create_task(listen())], return_when=asyncio.FIRST_COMPLETED)
                    for t in pending: t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
            except Exception as exc:
                log(f"[RECONNECT] {exc}")
                await asyncio.sleep(2)
    finally:
        if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()): PID_FILE.unlink(missing_ok=True)


def main() -> None:
    if len(sys.argv) < 2:
        setup_once()
        return log("Done! Open the ClipSync website and click Allow once.")
    ws_url, room = parse_uri(sys.argv[1])
    if ws_url == "prefs":
        p, q = prefs(), parse_qs(urlparse("clipsync://" + room).query)
        if "send" in q: p["send"] = q["send"][0] in ("1", "true", "on")
        if "recv" in q: p["receive"] = q["recv"][0] in ("1", "true", "on")
        PREFS_FILE.write_text(json.dumps(p), encoding="utf-8")
        return
    stop_old()
    if ws_url == "stop" or not room: return PID_FILE.unlink(missing_ok=True)
    asyncio.run(run_sync(ws_url, room))


if __name__ == "__main__":
    main()

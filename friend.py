import asyncio
import base64
import ctypes
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import traceback
import winreg
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PID_FILE = Path(tempfile.gettempdir()) / "clipsync_client.pid"
LOG_FILE = Path(tempfile.gettempdir()) / "clipsync_client.log"
PREFS_FILE = Path(tempfile.gettempdir()) / "clipsync_prefs.json"
LOCK = threading.Lock()
MAX_DIM = 1400
MAX_PNG_BYTES = 1_200_000
MAX_WS_BYTES = 4 * 1024 * 1024


def log(msg: str) -> None:
    if sys.stdout is not None:
        print(msg, flush=True)
    else:
        try:
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except Exception:
            pass


def get_pythonw() -> str:
    pyw = Path(sys.executable).with_name("pythonw.exe")
    return str(pyw if pyw.exists() else Path(sys.executable))


def can_import(mod: str) -> bool:
    try:
        __import__(mod)
        return True
    except ImportError:
        return False


def setup_once() -> None:
    pkgs = [("websockets", "websockets"), ("pyperclip", "pyperclip"), ("PIL", "Pillow")]
    if sys.platform == "win32":
        pkgs.append(("win32clipboard", "pywin32"))
    missing = [pkg for mod, pkg in pkgs if not can_import(mod)]
    if missing:
        py_exe = Path(sys.executable).with_name("python.exe")
        pip_py = str(py_exe if py_exe.exists() else Path(sys.executable))
        log(f"[SETUP] Installing: {', '.join(missing)}")
        subprocess.check_call(
            [pip_py, "-m", "pip", "install", *missing],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    for mod, pkg in pkgs:
        if not can_import(mod):
            raise RuntimeError(f"Package '{pkg}' failed to import after install.")
    log(f"[OK] Python: {sys.executable}")
    log(f"[OK] Packages ready: {', '.join(pkg for _, pkg in pkgs)}")
    if sys.platform == "win32":
        launcher = get_pythonw()
        cmd = f'"{launcher}" "{Path(__file__).resolve()}" "%1"'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\clipsync") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:ClipSync Protocol")
            winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\clipsync\shell\open\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
        log(f"[OK] Registered clipsync:// -> {cmd}")


def launch_detached(uri: str) -> None:
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([get_pythonw(), str(Path(__file__).resolve()), uri], creationflags=flags, close_fds=True)
    log(f"[OK] Launched background sync for {uri}")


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


def stop_old() -> None:
    try:
        old = int(PID_FILE.read_text(encoding="utf-8").strip())
        if old != os.getpid():
            subprocess.run(["taskkill", "/PID", str(old), "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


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
    return f"{scheme}://{u.netloc}/ws/room/{room}?role=pc", room


def get_seq() -> int:
    return int(ctypes.windll.user32.GetClipboardSequenceNumber()) if sys.platform == "win32" else 0


def norm(text: str) -> str:
    return text.replace("\r\n", "\n").rstrip("\x00")


def img_hash(img) -> str:
    return hashlib.sha256(img.convert("RGB").tobytes()).hexdigest()


def img_to_url(img) -> tuple[str, str]:
    rgb = img.convert("RGB")
    if max(rgb.width, rgb.height) > MAX_DIM:
        s = MAX_DIM / max(rgb.width, rgb.height)
        rgb = rgb.resize((int(rgb.width * s), int(rgb.height * s)))
    buf = io.BytesIO()
    rgb.save(buf, format="PNG")
    if len(buf.getvalue()) <= MAX_PNG_BYTES:
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii"), "screenshot.png"
    jbuf = io.BytesIO()
    rgb.save(jbuf, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(jbuf.getvalue()).decode("ascii"), "screenshot.jpg"


async def run_sync(ws_url: str, room: str) -> None:
    if not (can_import("websockets") and can_import("pyperclip") and can_import("PIL")):
        setup_once()
    import pyperclip
    import websockets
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
        if not load_prefs().get("receive", True):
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
                log("[COPIED IMAGE]")
            else:
                text = norm(str(item.get("text", "")))
                if not text or text == state["text"]:
                    return
                with LOCK:
                    pyperclip.copy(text)
                state["text"], state["hash"], state["seq"] = text, "", get_seq()
                log(f"[COPIED TEXT] {text[:50]}")
        except Exception as exc:
            log(f"[CLIPBOARD ERROR] {exc}")

    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    k, v, h = read_clip()
    state = {"seq": get_seq(), "text": v if k == "text" else "", "hash": h if k == "image" else ""}
    loop = asyncio.get_running_loop()
    try:
        while True:
            try:
                async with websockets.connect(
                    ws_url,
                    max_size=MAX_WS_BYTES,
                    ping_interval=30,
                    ping_timeout=60,
                ) as ws:
                    log(f"[CONNECTED] room={room} url={ws_url}")

                    async def heartbeat() -> None:
                        while True:
                            await asyncio.sleep(20)
                            await ws.send(json.dumps({"type": "ping"}))

                    async def watch() -> None:
                        while True:
                            await asyncio.sleep(0.15)
                            if sys.platform == "win32" and get_seq() == state["seq"]:
                                continue
                            await asyncio.sleep(0.08)
                            ck, cv, ch = await loop.run_in_executor(None, read_clip)
                            if ck == "empty":
                                continue
                            new_seq = get_seq()
                            if ck == "image" and ch != state["hash"] and load_prefs().get("send", True):
                                url, name = await loop.run_in_executor(None, img_to_url, cv)
                                await ws.send(json.dumps({"type": "image", "data": url, "name": name}))
                                state["hash"], state["text"], state["seq"] = ch, "", new_seq
                                log(f"[SENT IMAGE] {name}")
                            elif ck == "text" and cv != state["text"] and load_prefs().get("send", True):
                                await ws.send(json.dumps({"type": "clip", "text": cv}))
                                state["text"], state["hash"], state["seq"] = cv, "", new_seq
                                log(f"[SENT TEXT] {cv[:50]}")
                            else:
                                state["seq"] = new_seq

                    async def listen() -> None:
                        async for raw in ws:
                            d = json.loads(raw)
                            t = d.get("type")
                            if t == "pong":
                                continue
                            if t == "init":
                                log(f"[ROOM] devices={d.get('devices', 1)} pcs={d.get('pcs', 1)}")
                                if d.get("history"):
                                    await loop.run_in_executor(None, apply_item, d["history"][0], state)
                            elif t == "presence":
                                log(f"[ROOM] devices={d.get('devices', 1)} pcs={d.get('pcs', 1)}")
                            elif t == "clip":
                                await loop.run_in_executor(None, apply_item, d, state)
                            elif t == "error":
                                log(f"[SERVER ERROR] {d.get('message', '')}")
                            elif t == "clear":
                                state["text"], state["hash"] = "", ""

                    tasks = [
                        asyncio.create_task(heartbeat()),
                        asyncio.create_task(watch()),
                        asyncio.create_task(listen()),
                    ]
                    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    log("[DISCONNECTED] Reconnecting in 2s...")
                    await asyncio.sleep(2)
            except Exception as exc:
                log(f"[RECONNECT] {exc}")
                await asyncio.sleep(2)
    finally:
        if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            PID_FILE.unlink(missing_ok=True)


def main() -> None:
    try:
        args = sys.argv[1:]
        if not args or args[0] == "--setup":
            setup_once()
            log("Done! Open the ClipSync website and click Allow once.")
            return
        if args[0] == "--launch" and len(args) > 1:
            launch_detached(args[1])
            return
        ws_url, room = parse_uri(args[0])
        if ws_url == "prefs":
            p = load_prefs()
            q = parse_qs(urlparse("clipsync://" + room).query)
            if "send" in q:
                p["send"] = q["send"][0] in ("1", "true", "on")
            if "recv" in q:
                p["receive"] = q["recv"][0] in ("1", "true", "on")
            save_prefs(p)
            return
        stop_old()
        if ws_url == "stop" or not room:
            PID_FILE.unlink(missing_ok=True)
            log("Stopped ClipSync PC client.")
            return
        asyncio.run(run_sync(ws_url, room))
    except Exception:
        log("[FATAL]\n" + traceback.format_exc())


if __name__ == "__main__":
    main()

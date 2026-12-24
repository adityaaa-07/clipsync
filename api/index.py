import datetime
import json
import re
import secrets
import string
import uuid
from pathlib import Path
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
INDEX_FILE = Path(__file__).resolve().parent.parent / "index.html"
FRIEND_FILE = Path(__file__).resolve().parent.parent / "friend.py"
ROOMS: dict[str, dict] = {}
LOBBY_CLIENTS: set[WebSocket] = set()
ALPHABET = string.ascii_uppercase + string.digits
ROOM_RE = re.compile(r"^[A-Za-z0-9]{4,12}$")
RESERVED = {"api", "ws", "docs", "redoc", "admin", "login", "static", "public", "utility"}
URL_RE = re.compile(r"^(https?://\S+|www\.\S+\.\S+)$", re.IGNORECASE)
MAX_HISTORY = 20
MAX_IMAGE_LEN = 3_500_000


@app.middleware("http")
async def security_headers(request: Request, call_next):
    res = await call_next(request)
    res.headers["X-Content-Type-Options"] = "nosniff"
    res.headers["X-Frame-Options"] = "DENY"
    res.headers["Referrer-Policy"] = "no-referrer"
    return res


def clean_code(raw: str) -> str:
    return "".join(ch for ch in raw.upper() if ch.isalnum())


def generate_code() -> str:
    code = "".join(secrets.choice(ALPHABET) for _ in range(6))
    while code in ROOMS:
        code = "".join(secrets.choice(ALPHABET) for _ in range(6))
    return code


def classify_text(text: str) -> str:
    s = text.strip()
    return "url" if "\n" not in s and URL_RE.match(s) else "text"


def parse_message(raw: str) -> dict | None:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        kind = data.get("type")
        if kind == "clear":
            return {"action": "clear"}
        if kind == "image":
            img = data.get("data", "")
            if isinstance(img, str) and img.startswith("data:image/") and len(img) <= MAX_IMAGE_LEN:
                return {"action": "add", "kind": "image", "data": img, "name": str(data.get("name") or "photo.png")[:80]}
        elif kind in ("clip", "update") and data.get("text"):
            text = str(data["text"])
            return {"action": "add", "kind": classify_text(text), "text": text}
    except json.JSONDecodeError:
        pass
    return None


async def send_all(clients: set[WebSocket], payload: str, skip: WebSocket | None = None) -> None:
    for client in list(clients):
        if client is not skip:
            try:
                await client.send_text(payload)
            except Exception:
                clients.discard(client)


async def broadcast_stats() -> None:
    payload = json.dumps({"type": "stats", "count": len(ROOMS)})
    await send_all(LOBBY_CLIENTS, payload)
    for room in list(ROOMS.values()):
        await send_all(room["clients"], payload)


def presence_payload(room: dict) -> str:
    return json.dumps({"type": "presence", "devices": len(room["clients"]), "pcs": len(room["pcs"])})


@app.get("/")
def serve_home() -> FileResponse:
    return FileResponse(INDEX_FILE)


@app.get("/favicon.ico")
def serve_favicon() -> Response:
    return Response(status_code=204)


@app.get("/api/rooms/new")
async def create_room() -> dict[str, str]:
    code = generate_code()
    ROOMS[code] = {"history": [], "clients": set(), "pcs": set()}
    await broadcast_stats()
    return {"room_code": code}


@app.get("/api/friend.py")
def download_friend() -> Response:
    if not FRIEND_FILE.exists():
        return Response(status_code=404)
    return FileResponse(FRIEND_FILE, filename="friend.py", media_type="text/plain")


@app.get("/api/setup.bat")
def download_setup(request: Request, room: str = "") -> Response:
    host = request.headers.get("host", request.url.netloc)
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    if proto not in ("http", "https") or not re.match(r"^[A-Za-z0-9.:-]+$", host):
        return Response(status_code=400)
    code = clean_code(room)
    target = f"clipsync://{host}/{code}" if ROOM_RE.match(code) else ""
    lines = [
        "@echo off",
        "title ClipSync PC Setup",
        'set "PY=python"',
        "python --version >nul 2>&1 || set \"PY=py -3\"",
        "%PY% --version >nul 2>&1 || (echo ERROR: Install Python from https://python.org/downloads/ first! & pause & exit /b 1)",
        'set "DIR=%LOCALAPPDATA%\\ClipSync"',
        'mkdir "%DIR%" >nul 2>&1',
        "echo Downloading ClipSync helper...",
        f'curl -fL "{proto}://{host}/api/friend.py" -o "%DIR%\\friend.py" || (echo ERROR: Download failed! & pause & exit /b 1)',
        "echo Setting up packages and protocol...",
        '%PY% "%DIR%\\friend.py" --setup || (echo ERROR: Setup failed! & pause & exit /b 1)',
    ]
    if target:
        lines.append(f'%PY% "%DIR%\\friend.py" --launch "{target}"')
    lines.extend([
        "echo.",
        "echo DONE! ClipSync PC auto-sync is installed and running.",
        "pause",
    ])
    return Response(
        content="\r\n".join(lines),
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="ClipSync-Setup.bat"'},
    )


@app.websocket("/ws/lobby")
async def ws_lobby(ws: WebSocket) -> None:
    await ws.accept()
    LOBBY_CLIENTS.add(ws)
    try:
        await ws.send_text(json.dumps({"type": "stats", "count": len(ROOMS)}))
        while True:
            raw = await ws.receive_text()
            if '"ping"' in raw:
                await ws.send_text(json.dumps({"type": "pong"}))
    except WebSocketDisconnect:
        pass
    finally:
        LOBBY_CLIENTS.discard(ws)


@app.websocket("/ws/room/{room_code}")
async def ws_room(ws: WebSocket, room_code: str) -> None:
    code = clean_code(room_code)
    if not ROOM_RE.match(code) or code.lower() in RESERVED:
        await ws.close(code=1008)
        return
    await ws.accept()
    is_pc = ws.query_params.get("role") == "pc"
    created = code not in ROOMS
    room = ROOMS.setdefault(code, {"history": [], "clients": set(), "pcs": set()})
    room.setdefault("pcs", set())
    room["clients"].add(ws)
    if is_pc:
        room["pcs"].add(ws)
    init_msg = {
        "type": "init",
        "history": [{k: v for k, v in it.items() if k != "_ts"} for it in room["history"]],
        "count": len(ROOMS),
        "devices": len(room["clients"]),
        "pcs": len(room["pcs"]),
    }
    await ws.send_text(json.dumps(init_msg))
    if created:
        await broadcast_stats()
    else:
        await send_all(room["clients"], presence_payload(room), ws)
    try:
        while True:
            raw = await ws.receive_text()
            try:
                peek = json.loads(raw)
                if isinstance(peek, dict):
                    if peek.get("type") == "ping":
                        await ws.send_text(json.dumps({"type": "pong"}))
                        continue
                    if peek.get("type") == "image" and len(str(peek.get("data", ""))) > MAX_IMAGE_LEN:
                        await ws.send_text(json.dumps({"type": "error", "message": "Image too large (max ~2.5 MB)."}))
                        continue
            except json.JSONDecodeError:
                pass
            parsed = parse_message(raw)
            if not parsed:
                continue
            if parsed["action"] == "clear":
                room["history"].clear()
                await send_all(room["clients"], json.dumps({"type": "clear"}), ws)
                continue
            entry = {k: v for k, v in parsed.items() if k != "action"}
            hist = room["history"]
            now_str = datetime.datetime.now().strftime("%H:%M:%S")
            now_ts = datetime.datetime.now().timestamp()
            dup = False
            for old in hist[:5]:
                if old.get("kind") != entry["kind"]:
                    continue
                same = (old.get("data") == entry["data"]) if entry["kind"] == "image" else (old.get("text") == entry["text"])
                if same and (old is hist[0] or now_ts - old.get("_ts", 0) < 3):
                    dup = True
                    break
            if dup:
                continue
            item = {"id": uuid.uuid4().hex[:8], "time": now_str, "_ts": now_ts, **entry}
            hist.insert(0, item)
            del hist[MAX_HISTORY:]
            public_item = {k: v for k, v in item.items() if k != "_ts"}
            await send_all(room["clients"], json.dumps({"type": "clip", **public_item}), ws)
            await ws.send_text(json.dumps({"type": "ack", "kind": item["kind"], "time": item["time"]}))
    except WebSocketDisconnect:
        pass
    finally:
        room["clients"].discard(ws)
        room["pcs"].discard(ws)
        if not room["clients"] and code in ROOMS:
            del ROOMS[code]
            await broadcast_stats()
        elif code in ROOMS:
            await send_all(room["clients"], presence_payload(room))


@app.get("/{room_code}")
def serve_room(room_code: str) -> Response:
    return Response(status_code=404) if (not ROOM_RE.match(room_code) or room_code.lower() in RESERVED) else FileResponse(INDEX_FILE)

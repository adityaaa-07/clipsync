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
ROOMS: dict[str, dict] = {}
LOBBY_CLIENTS: set[WebSocket] = set()
ALPHABET = string.ascii_uppercase + string.digits
ROOM_RE = re.compile(r"^[A-Za-z0-9]{4,12}$")
RESERVED = {"api", "ws", "docs", "redoc", "admin", "login", "static", "public"}
URL_RE = re.compile(r"^(https?://\S+|www\.\S+\.\S+)$", re.IGNORECASE)
MAX_HISTORY = 20
MAX_IMAGE_LEN = 3_500_000


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def clean_code(raw: str) -> str:
    return "".join(ch for ch in raw.upper() if ch.isalnum())


def generate_code() -> str:
    code = "".join(secrets.choice(ALPHABET) for _ in range(6))
    while code in ROOMS:
        code = "".join(secrets.choice(ALPHABET) for _ in range(6))
    return code


def classify_text(text: str) -> str:
    stripped = text.strip()
    if "\n" not in stripped and URL_RE.match(stripped):
        return "url"
    return "text"


def parse_message(raw: str) -> dict | None:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        msg_type = data.get("type")
        if msg_type == "clear":
            return {"action": "clear"}
        if msg_type == "image":
            img_data = data.get("data", "")
            if isinstance(img_data, str) and img_data.startswith("data:image/") and len(img_data) <= MAX_IMAGE_LEN:
                name = str(data.get("name") or "photo.png")[:80]
                return {"action": "add", "kind": "image", "data": img_data, "name": name}
            return None
        if msg_type in ("clip", "update"):
            text = str(data.get("text", ""))
            if not text:
                return None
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


@app.get("/")
def serve_home() -> FileResponse:
    return FileResponse(INDEX_FILE)


@app.get("/favicon.ico")
def serve_favicon() -> Response:
    return Response(status_code=204)


@app.get("/api/rooms/new")
async def create_room() -> dict[str, str]:
    code = generate_code()
    ROOMS[code] = {"history": [], "clients": set()}
    await broadcast_stats()
    return {"room_code": code}


@app.websocket("/ws/lobby")
async def ws_lobby(ws: WebSocket) -> None:
    await ws.accept()
    LOBBY_CLIENTS.add(ws)
    try:
        await ws.send_text(json.dumps({"type": "stats", "count": len(ROOMS)}))
        while True:
            await ws.receive_text()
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
    created = code not in ROOMS
    room = ROOMS.setdefault(code, {"history": [], "clients": set()})
    room["clients"].add(ws)
    init_payload = {
        "type": "init",
        "history": room["history"],
        "count": len(ROOMS),
        "devices": len(room["clients"]),
    }
    await ws.send_text(json.dumps(init_payload))
    if created:
        await broadcast_stats()
    else:
        await send_all(room["clients"], json.dumps({"type": "presence", "devices": len(room["clients"])}), ws)
    try:
        while True:
            parsed = parse_message(await ws.receive_text())
            if not parsed:
                continue
            if parsed["action"] == "clear":
                room["history"].clear()
                await send_all(room["clients"], json.dumps({"type": "clear"}), ws)
                continue
            entry = {k: v for k, v in parsed.items() if k != "action"}
            item = {"id": uuid.uuid4().hex[:8], "time": datetime.datetime.now().strftime("%H:%M:%S"), **entry}
            room["history"].insert(0, item)
            del room["history"][MAX_HISTORY:]
            await send_all(room["clients"], json.dumps({"type": "clip", **item}), ws)
            await ws.send_text(json.dumps({"type": "ack", "kind": item["kind"], "time": item["time"]}))
    except WebSocketDisconnect:
        pass
    finally:
        room["clients"].discard(ws)
        if not room["clients"] and code in ROOMS:
            del ROOMS[code]
            await broadcast_stats()
        elif code in ROOMS:
            await send_all(room["clients"], json.dumps({"type": "presence", "devices": len(room["clients"])}))


@app.get("/{room_code}")
def serve_room(room_code: str) -> Response:
    if not ROOM_RE.match(room_code) or room_code.lower() in RESERVED:
        return Response(status_code=404)
    return FileResponse(INDEX_FILE)

import json
import secrets
import string
from pathlib import Path
from fastapi import FastAPI, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

app = FastAPI()
INDEX_FILE = Path(__file__).resolve().parent.parent / "index.html"
ROOMS: dict[str, dict] = {}
LOBBY_CLIENTS: set[WebSocket] = set()
ALPHABET = string.ascii_uppercase + string.digits


def clean_code(raw: str) -> str:
    return "".join(ch for ch in raw.upper() if ch.isalnum())


def generate_code() -> str:
    code = "".join(secrets.choice(ALPHABET) for _ in range(6))
    while code in ROOMS:
        code = "".join(secrets.choice(ALPHABET) for _ in range(6))
    return code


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
    ROOMS[code] = {"text": "", "clients": set()}
    await broadcast_stats()
    return {"room_code": code}


@app.get("/api/rooms/count")
async def room_count() -> dict[str, int]:
    return {"count": len(ROOMS)}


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
    if not code:
        await ws.close(code=1008)
        return
    await ws.accept()
    created = code not in ROOMS
    room = ROOMS.setdefault(code, {"text": "", "clients": set()})
    room["clients"].add(ws)
    await ws.send_text(json.dumps({"type": "init", "text": room["text"], "count": len(ROOMS)}))
    if created:
        await broadcast_stats()
    try:
        while True:
            data = json.loads(await ws.receive_text())
            if data.get("type") == "update":
                room["text"] = str(data.get("text", ""))
                await send_all(room["clients"], json.dumps({"type": "update", "text": room["text"]}), ws)
    except (WebSocketDisconnect, json.JSONDecodeError):
        pass
    finally:
        room["clients"].discard(ws)
        if not room["clients"] and code in ROOMS:
            del ROOMS[code]
            await broadcast_stats()


@app.get("/{room_code}")
def serve_room(room_code: str) -> FileResponse:
    return FileResponse(INDEX_FILE)

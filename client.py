import asyncio
import json
import sys

import pyperclip
import websockets


def normalize_host(raw: str) -> str:
    host = raw.strip().removeprefix("https://").removeprefix("http://")
    return host.rstrip("/")


async def watch_clipboard(ws, state: dict[str, str]) -> None:
    while True:
        await asyncio.sleep(0.5)
        current = pyperclip.paste() or ""
        if current != state["last_seen"]:
            state["last_seen"] = current
            await ws.send(json.dumps({"type": "update", "text": current}))
            print("Sent clipboard update")


async def listen_updates(ws, state: dict[str, str]) -> None:
    async for raw in ws:
        data = json.loads(raw)
        if data.get("type") in ("init", "update"):
            text = str(data.get("text", ""))
            if text != state["last_seen"]:
                state["last_seen"] = text
                pyperclip.copy(text)
                print("Updated local clipboard")


async def main() -> None:
    raw_host = sys.argv[1] if len(sys.argv) > 1 else input("Vercel app URL: ")
    raw_room = sys.argv[2] if len(sys.argv) > 2 else input("Room code: ")
    host = normalize_host(raw_host)
    room = "".join(ch for ch in raw_room.upper() if ch.isalnum())
    ws_url = f"wss://{host}/ws/room/{room}"
    state = {"last_seen": pyperclip.paste() or ""}

    while True:
        try:
            async with websockets.connect(ws_url) as ws:
                print(f"Connected to {ws_url}")
                await asyncio.gather(
                    watch_clipboard(ws, state),
                    listen_updates(ws, state),
                )
        except KeyboardInterrupt:
            return
        except Exception as exc:
            print(f"Reconnecting ({exc})...")
            await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())

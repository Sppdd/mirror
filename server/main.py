import asyncio
import json
import os
import base64

from dotenv import load_dotenv
from pathlib import Path

load_dotenv()

# Tell google-genai to use Vertex AI (can be overridden by .env)
os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "1")
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", "us-central1")

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

from google.genai.types import Part, Content, Blob
from google.adk.runners import InMemoryRunner
from google.adk.agents import LiveRequestQueue
from google.adk.agents.run_config import RunConfig

from mirror_agent.agent import root_agent

# ─────────────────────────────── App Setup ────────────────────────────────── #

APP_NAME = "MirrorApp"
app = FastAPI(title=APP_NAME)

# ─────────────────────────── Agent Session Logic ───────────────────────────── #

async def start_agent_session(user_id: str, is_audio: bool = False):
    """Creates an ADK InMemoryRunner session, returns (live_events, live_request_queue)."""
    runner = InMemoryRunner(app_name=APP_NAME, agent=root_agent)

    session = await runner.session_service.create_session(
        app_name=APP_NAME,
        user_id=user_id,
    )

    modality = "AUDIO" if is_audio else "TEXT"
    run_config = RunConfig(response_modalities=[modality])
    live_request_queue = LiveRequestQueue()

    live_events = runner.run_live(
        session=session,
        live_request_queue=live_request_queue,
        run_config=run_config,
    )
    return live_events, live_request_queue


async def agent_to_client_messaging(websocket: WebSocket, live_events):
    """Streams ADK agent events → WebSocket client.
    
    Follows the canonical ADK message format:
      - Audio: { "mime_type": "audio/pcm", "data": "<base64>" }
      - Text:  { "mime_type": "text/plain", "data": "<text>" }
      - Turn:  { "turn_complete": bool, "interrupted": bool }
    Also wraps model text output in the Gemini Live 'serverContent' format
    expected by the Flutter app.
    """
    try:
        async for event in live_events:
            # Turn completion signals
            if event.turn_complete or event.interrupted:
                msg = {"turn_complete": event.turn_complete, "interrupted": event.interrupted}
                await websocket.send_text(json.dumps(msg))
                print(f"[AGENT → CLIENT]: {msg}")
                continue

            part: Part = (
                event.content and event.content.parts and event.content.parts[0]
            )
            if not part:
                continue

            # Audio response (from audio sessions)
            if part.inline_data and part.inline_data.mime_type.startswith("audio/pcm"):
                audio_data = part.inline_data.data
                if audio_data:
                    msg = {
                        "mime_type": "audio/pcm",
                        "data": base64.b64encode(audio_data).decode("ascii"),
                    }
                    await websocket.send_text(json.dumps(msg))
                    print(f"[AGENT → CLIENT]: audio/pcm {len(audio_data)} bytes")
                continue

            # Partial text response
            if part.text and event.partial:
                # ADK web UI format
                msg = {"mime_type": "text/plain", "data": part.text}
                await websocket.send_text(json.dumps(msg))
                print(f"[AGENT → CLIENT]: {part.text[:60]}")

    except Exception as e:
        print(f"[agent_to_client_messaging] error: {e}")


async def client_to_agent_messaging(websocket: WebSocket, live_request_queue: LiveRequestQueue):
    """Relays WebSocket client messages → ADK agent.

    Accepts two canonical ADK formats:
      - { "mime_type": "text/plain",  "data": "<text>" }
      - { "mime_type": "audio/pcm",   "data": "<base64>" }

    Also handles the Flutter `realtimeInput` / `clientContent` payload format
    for backwards compatibility.
    """
    try:
        while True:
            raw = await websocket.receive_text()
            message = json.loads(raw)

            mime_type = message.get("mime_type")
            data = message.get("data")

            if mime_type == "text/plain" and data:
                content = Content(role="user", parts=[Part.from_text(text=data)])
                live_request_queue.send_content(content=content)
                print(f"[CLIENT → AGENT]: text: {data[:60]}")

            elif mime_type == "audio/pcm" and data:
                decoded = base64.b64decode(data)
                live_request_queue.send_realtime(Blob(data=decoded, mime_type="audio/pcm"))
                print(f"[CLIENT → AGENT]: audio/pcm {len(decoded)} bytes")

            # Flutter app native format (backwards compat)
            elif "realtimeInput" in message:
                for chunk in message["realtimeInput"].get("mediaChunks", []):
                    chunk_type = chunk.get("mimeType", "")
                    chunk_data = chunk.get("data", "")
                    if chunk_data:
                        decoded = base64.b64decode(chunk_data)
                        live_request_queue.send_realtime(Blob(data=decoded, mime_type=chunk_type))

            elif "clientContent" in message:
                for turn in message["clientContent"].get("turns", []):
                    for p in turn.get("parts", []):
                        text = p.get("text")
                        if text:
                            content = Content(role="user", parts=[Part.from_text(text=text)])
                            live_request_queue.send_content(content=content)

    except WebSocketDisconnect:
        print("[CLIENT → AGENT]: client disconnected")
    except Exception as e:
        print(f"[client_to_agent_messaging] error: {e}")


# ────────────────────────────── WebSocket Routes ────────────────────────────── #

@app.websocket("/ws/{user_id}")
async def websocket_adk_web(websocket: WebSocket, user_id: str, is_audio: str = "false"):
    """Canonical ADK web / custom client endpoint.
    
    Usage: ws://localhost:8000/ws/some_user_id?is_audio=false
    """
    await websocket.accept()
    print(f"[WS] client #{user_id} connected (audio={is_audio})")

    live_request_queue = None
    try:
        live_events, live_request_queue = await start_agent_session(user_id, is_audio == "true")

        a2c = asyncio.create_task(agent_to_client_messaging(websocket, live_events))
        c2a = asyncio.create_task(client_to_agent_messaging(websocket, live_request_queue))

        await asyncio.wait([a2c, c2a], return_when=asyncio.FIRST_EXCEPTION)
        for t in [a2c, c2a]:
            if not t.done():
                t.cancel()
    except Exception as e:
        print(f"[WS] error: {e}")
    finally:
        if live_request_queue:
            live_request_queue.close()
        try:
            await websocket.close()
        except Exception:
            pass
        print(f"[WS] client #{user_id} disconnected")


@app.websocket("/ws/interact")
async def websocket_flutter(websocket: WebSocket):
    """Flutter app endpoint (keeps old path working)."""
    await websocket_adk_web(websocket, user_id="flutter_user", is_audio="false")


@app.get("/")
def read_root():
    return {"message": f"{APP_NAME} running – agent: {root_agent.name}"}

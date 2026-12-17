import os
import secrets
import threading

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket
from loguru import logger
from pyngrok import ngrok
from twilio.rest import Client as TwilioClient

from pipecat.runner.utils import parse_telephony_websocket

from src.bot import run_bot
from src.scenarios import get_scenario

load_dotenv()

# --- Safety constants ---
# The ONLY number the bot ever calls. Set it in .env; nothing at runtime can change it.
TARGET_NUMBER = os.getenv("TARGET_PHONE_NUMBER", "").strip()
MAX_CALL_DURATION_SECONDS = 300
MAX_CALLS_PER_SESSION = 15

# --- Twilio client ---
twilio_client = TwilioClient(
    os.getenv("TWILIO_ACCOUNT_SID"),
    os.getenv("TWILIO_AUTH_TOKEN"),
)

# --- State ---
ngrok_url = None
call_count = 0
# Set by the WebSocket handler when run_bot returns (i.e. all save logic + pipeline
# teardown is complete). The CLI waits on this so the menu doesn't reappear until
# every bot log line has flushed.
call_finished_event = threading.Event()
# One-time token for each call we place, mapped to that call's Twilio SID.
# The /ws handler only starts the bot for a connection that presents one of these
# tokens with the matching call SID, so nobody else who finds the ngrok URL can
# start a call session. The SID is None for the moment between sending the call
# to Twilio and getting its SID back.
pending_calls: dict[str, str | None] = {}
pending_calls_lock = threading.Lock()

app = FastAPI()


def start_ngrok(port: int) -> str:
    """Start ngrok tunnel and return the public URL (without scheme)."""
    global ngrok_url
    auth_token = os.getenv("NGROK_AUTH_TOKEN")
    if auth_token:
        ngrok.set_auth_token(auth_token)
    tunnel = ngrok.connect(port, "http")
    # tunnel.public_url is like "https://xxxx.ngrok-free.app"
    ngrok_url = tunnel.public_url.replace("https://", "").replace("http://", "")
    logger.info(f"ngrok tunnel: wss://{ngrok_url}/ws")
    return ngrok_url


def stop_ngrok():
    ngrok.kill()


def wait_for_call_end(timeout: float = 600.0) -> bool:
    """Block until run_bot signals completion. Returns True if signalled, False on timeout."""
    return call_finished_event.wait(timeout=timeout)


def make_call(scenario_id: str) -> str:
    """Initiate a Twilio outbound call. Returns the call SID."""
    global call_count

    if call_count >= MAX_CALLS_PER_SESSION:
        raise RuntimeError(f"Session limit reached ({MAX_CALLS_PER_SESSION} calls)")

    if not TARGET_NUMBER:
        raise RuntimeError("Set TARGET_PHONE_NUMBER in .env to the number you want to test")

    call_finished_event.clear()

    if not ngrok_url:
        raise RuntimeError("ngrok tunnel not started — call start_ngrok() first")

    scenario = get_scenario(scenario_id)
    if not scenario:
        raise ValueError(f"Unknown scenario: {scenario_id}")

    token = secrets.token_urlsafe(32)  # URL-safe characters only, so no XML escaping needed
    with pending_calls_lock:
        pending_calls[token] = None

    twiml = (
        f'<Response><Connect><Stream url="wss://{ngrok_url}/ws">'
        f'<Parameter name="scenario_id" value="{scenario.id}"/>'
        f'<Parameter name="token" value="{token}"/>'
        f'</Stream></Connect></Response>'
    )

    try:
        call = twilio_client.calls.create(
            to=TARGET_NUMBER,
            from_=os.getenv("TWILIO_PHONE_NUMBER"),
            twiml=twiml,
            record=True,
            time_limit=MAX_CALL_DURATION_SECONDS,
        )
    except Exception:
        with pending_calls_lock:
            pending_calls.pop(token, None)
        raise

    with pending_calls_lock:
        if token in pending_calls:  # still unused
            pending_calls[token] = call.sid

    call_count += 1
    logger.info(f"Call initiated: SID={call.sid}, scenario={scenario_id} ({call_count}/{MAX_CALLS_PER_SESSION})")
    return call.sid


def claim_call(token: str | None, call_sid: str | None) -> bool:
    """Accept a stream only if it carries an unused token from make_call() and,
    once Twilio has given us the SID, the matching call SID. Each token works once."""
    if not token or not call_sid:
        return False
    with pending_calls_lock:
        for known_token, expected_sid in pending_calls.items():
            if secrets.compare_digest(known_token, token):
                if expected_sid is not None and not secrets.compare_digest(expected_sid, call_sid):
                    return False
                del pending_calls[known_token]
                return True
    return False


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    authorized = False

    try:
        transport_type, call_data = await parse_telephony_websocket(websocket)
        logger.info(f"WebSocket connected: transport={transport_type}")

        body = call_data.get("body") or {}
        if transport_type != "twilio" or not claim_call(body.get("token"), call_data.get("call_id")):
            logger.warning("Rejected a WebSocket connection that isn't one of our calls")
            await websocket.close(code=1008)
            return
        authorized = True

        # Extract scenario from TwiML <Parameter>
        scenario_id = body.get("scenario_id")
        scenario = get_scenario(scenario_id)
        if not scenario:
            logger.error(f"Unknown scenario: {scenario_id}")
            return

        await run_bot(websocket, call_data, scenario)

    except Exception:
        logger.exception("Error in WebSocket handler")
    finally:
        # Signal the CLI that the bot is fully done (all save logic ran, all
        # pipeline teardown finished) so the menu can safely reappear. Rejected
        # connections don't count: they never belonged to the call the CLI waits on.
        if authorized:
            call_finished_event.set()

import asyncio
import sys
import threading
import time
from pathlib import Path

# Windows asyncio fix — must be before any async code
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import uvicorn
from dotenv import load_dotenv
from loguru import logger

from src.scenarios import list_scenarios
from src.server import TARGET_NUMBER, app, make_call, start_ngrok, stop_ngrok, wait_for_call_end

load_dotenv()

SERVER_PORT = 8765
RECORDINGS_DIR = Path("recordings")
TRANSCRIPTS_DIR = Path("transcripts")


def print_menu():
    print("\n" + "=" * 50)
    print("  Patient Voice Bot — Scenario Menu")
    print("=" * 50)
    scenarios = list_scenarios()
    for i, s in enumerate(scenarios, 1):
        print(f"  {i:2d}. [{s.id}] {s.name}")
    print(f"  {'q':>3}. Quit")
    print("=" * 50)


def print_saved_files():
    print("\n" + "=" * 50)
    print("  Saved Files")
    print("=" * 50)
    recordings = sorted(RECORDINGS_DIR.glob("*.mp3"))
    transcripts = sorted(TRANSCRIPTS_DIR.glob("*.txt"))
    if recordings:
        print(f"\n  Recordings ({len(recordings)}):")
        for r in recordings:
            size_kb = r.stat().st_size / 1024
            print(f"    {r.name}  ({size_kb:.0f} KB)")
    else:
        print("\n  No recordings saved.")
    if transcripts:
        print(f"\n  Transcripts ({len(transcripts)}):")
        for t in transcripts:
            print(f"    {t.name}")
    else:
        print("\n  No transcripts saved.")
    print("=" * 50)


def run_server():
    """Run uvicorn in a background thread."""
    uvicorn.run(app, host="127.0.0.1", port=SERVER_PORT, log_level="warning")  # ngrok forwards to localhost


def main():
    # Start FastAPI server in background
    server_thread = threading.Thread(target=run_server, daemon=True)
    server_thread.start()
    time.sleep(1)  # Let server start
    logger.info(f"Server running on port {SERVER_PORT}")

    # Start ngrok tunnel
    try:
        url = start_ngrok(SERVER_PORT)
        logger.info(f"ngrok ready: {url}")
    except Exception:
        logger.exception("Failed to start ngrok")
        return

    scenarios = list_scenarios()

    try:
        while True:
            print_menu()
            choice = input("\nSelect scenario (number or 'q'): ").strip()

            if choice.lower() == "q":
                break

            try:
                idx = int(choice) - 1
                if 0 <= idx < len(scenarios):
                    scenario = scenarios[idx]
                    print(f"\nCalling with scenario: {scenario.name} ({scenario.id})")
                    print(f"Patient: {scenario.patient_name}")
                    print(f"Target: {TARGET_NUMBER or '(TARGET_PHONE_NUMBER is not set)'}")
                    print()

                    confirm = input("Start call? (y/n): ").strip().lower()
                    if confirm != "y":
                        print("Skipped.")
                        continue

                    call_sid = make_call(scenario.id)
                    print(f"Call started (SID: {call_sid})")
                    print("Call in progress — will return to menu automatically when call ends.")
                    print("(Ctrl+C to abort)")
                    try:
                        signalled = wait_for_call_end()
                        if signalled:
                            print("Call ended.")
                        else:
                            print("Wait timed out — returning to menu.")
                    except KeyboardInterrupt:
                        print("\nAborted wait — returning to menu.")
                else:
                    print("Invalid number.")
            except ValueError:
                print("Invalid input.")
            except Exception:
                logger.exception("Call failed")

    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        stop_ngrok()
        print_saved_files()
        logger.info("Cleanup complete.")


if __name__ == "__main__":
    main()

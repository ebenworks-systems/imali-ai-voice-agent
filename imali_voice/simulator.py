"""A local stand-in for Twilio Conversation Relay.

It does what Twilio does on a call, minus the audio: it asks ``POST /twiml`` how to answer, opens the
WebSocket named in the TwiML, sends ``setup``, then sends each caller line as a final ``prompt`` and reads
the agent's ``text`` tokens back. To interrupt, it sends ``interrupt`` partway through a reply with the
words received so far, then the caller's next line, as Twilio does when a caller talks over the agent.

    # against a running service (started with ALLOW_UNSIGNED=1 and a real model)
    python -m imali_voice.simulator --url http://127.0.0.1:8080 confirm interrupt

    # fully offline, with the scripted stand-in model
    python -m imali_voice.simulator --offline all

    # type the caller's lines yourself
    python -m imali_voice.simulator --url http://127.0.0.1:8080 --interactive

What it measures, per turn: the time from sending the caller's final prompt to receiving the agent's first
text token. That is the service's share of the delay (model and gateway included). It leaves out Twilio's
speech recognition before the prompt and the speech synthesis after the token, which only a real call shows.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import socket
import statistics
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import httpx
import websockets

from .config import ROOT, Settings

SCENARIOS = ROOT / "data" / "scenarios.json"


def next_friday(today: date) -> date:
    return today + timedelta(days=(4 - today.weekday()) % 7 or 7)


def load_scenarios(today: date) -> dict[str, Any]:
    raw = json.loads(SCENARIOS.read_text())
    raw.pop("about", None)
    friday = next_friday(today).isoformat()
    for sc in raw.values():
        sc["replies"] = [r.replace("{friday}", friday) for r in sc.get("replies", [])]
        if sc.get("expect_on") == "{friday}":
            sc["expect_on"] = friday
    return raw


def as_expected(outcome: dict[str, Any], scenario: dict[str, Any]) -> bool:
    """The record holds the outcome the caller gave: its kind, and for a promise the day and the amount."""
    if outcome.get("kind") != scenario.get("expect"):
        return False
    if scenario.get("expect_on") and outcome.get("on") != scenario["expect_on"]:
        return False
    if scenario.get("expect_amount_cents") and outcome.get("amount_cents") != scenario["expect_amount_cents"]:
        return False
    return True


def caller_number(call_sid: str) -> str:
    """A different made-up caller for each call, from the 555-0100 to 555-0199 block kept for fiction."""
    return "+1202555" + format(100 + int(hashlib.sha256(call_sid.encode()).hexdigest(), 16) % 100, "04d")


async def fetch_twiml(base: str, call_sid: str, invoice: str | None) -> tuple[str, str, dict[str, str]]:
    params = {"invoice": invoice} if invoice else None
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(base.rstrip("/") + "/twiml", params=params,
                              data={"CallSid": call_sid, "From": caller_number(call_sid), "To": "+12025550199"})
    r.raise_for_status()
    root = ElementTree.fromstring(r.text)
    relay = root.find("./Connect/ConversationRelay")
    if relay is None:
        raise RuntimeError(f"no ConversationRelay in the TwiML: {r.text[:200]}")
    custom = {p.get("name", ""): p.get("value", "") for p in relay.findall("Parameter")}
    return relay.get("url", ""), relay.get("welcomeGreeting", ""), custom


class Call:
    def __init__(self, ws: Any, verbose: bool = True) -> None:
        self.ws = ws
        self.verbose = verbose
        self.ended = False
        self.turns: list[dict[str, Any]] = []

    def show(self, who: str, text: str, note: str = "") -> None:
        if self.verbose:
            print(f"  {who:<7} {text}{('   [' + note + ']') if note else ''}")

    async def caller_says(self, text: str, interrupt_after_words: int | None = None,
                          next_after_s: float | None = None) -> dict[str, Any]:
        self.show("caller", text)
        sent = time.perf_counter()
        await self.ws.send(json.dumps({"type": "prompt", "voicePrompt": text, "lang": "en-US", "last": True}))
        turn: dict[str, Any] = {"caller": text, "first_token_ms": None, "agent": ""}
        if next_after_s is not None:
            # The caller keeps talking before any reply is heard: return at once, the next line follows.
            await asyncio.sleep(next_after_s)
            turn["added_words"] = True
            self.turns.append(turn)
            return turn
        words = 0
        while True:
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=20)
            except (asyncio.TimeoutError, websockets.ConnectionClosed):
                break
            msg = json.loads(raw)
            if msg.get("type") == "end":
                self.ended = True
                self.show("twilio", "session ended by the agent", msg.get("handoffData", ""))
                break
            if msg.get("type") != "text":
                continue
            if turn["first_token_ms"] is None:
                turn["first_token_ms"] = round((time.perf_counter() - sent) * 1000, 1)
            turn["agent"] += msg.get("token", "")
            words = len(turn["agent"].split())
            if interrupt_after_words and words >= interrupt_after_words and not msg.get("last"):
                # Twilio reports the words its speech had reached when the caller cut in, not every word
                # sent: a model can send a whole sentence in one piece, long before it is all spoken.
                heard = " ".join(turn["agent"].split()[:interrupt_after_words])
                await self.ws.send(json.dumps({"type": "interrupt", "utteranceUntilInterrupt": heard,
                                               "durationUntilInterruptMs": int(interrupt_after_words / 2.6 * 1000)}))
                turn["interrupted_after"] = heard
                self.show("agent", heard + " —", f"cut off after {interrupt_after_words} words")
                await self.drain(0.2)
                break
            if msg.get("last"):
                break
        if "interrupted_after" not in turn:
            self.show("agent", turn["agent"].strip(), f"first token {turn['first_token_ms']} ms")
        self.turns.append(turn)
        return turn

    async def drain(self, seconds: float) -> None:
        """Twilio drops the words it had queued once the caller cuts in, so the simulator drops them too."""
        end = time.perf_counter() + seconds
        while (left := end - time.perf_counter()) > 0:
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=left)
            except (asyncio.TimeoutError, websockets.ConnectionClosed):
                return
            if json.loads(raw).get("type") == "end":
                self.ended = True
                return

    async def wait_for_end(self, seconds: float) -> None:
        if self.ended:
            return
        try:
            while True:
                msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=seconds))
                if msg.get("type") == "end":
                    self.ended = True
                    self.show("twilio", "session ended by the agent", msg.get("handoffData", ""))
                    return
                if msg.get("type") == "text":
                    self.show("agent", msg.get("token", ""))
        except (asyncio.TimeoutError, websockets.ConnectionClosed):
            return


async def run_scenario(base: str, name: str, scenario: dict[str, Any], verbose: bool = True,
                       end_wait_s: float = 12.0) -> dict[str, Any]:
    call_sid = "CAsim" + format(int(time.time() * 1000), "x") + re.sub(r"[^a-z]", "", name)[:6]
    ws_url, greeting, custom = await fetch_twiml(base, call_sid, scenario.get("invoice"))
    if verbose:
        print(f"\n{name}  ({call_sid})")
    async with websockets.connect(ws_url, max_size=2**20) as ws:
        call = Call(ws, verbose)
        call.show("agent", greeting, "welcome greeting, spoken by Twilio")
        await ws.send(json.dumps({"type": "setup", "sessionId": "VXsim", "callSid": call_sid,
                                  "from": caller_number(call_sid), "to": "+12025550199", "direction": "inbound",
                                  "callType": "PSTN", "customParameters": custom}))
        for step in scenario["caller"]:
            await call.caller_says(step["say"], step.get("interrupt_after_words"), step.get("next_after_s"))
            if call.ended:
                break
        await call.wait_for_end(end_wait_s)
    async with httpx.AsyncClient(timeout=10) as client:
        board = (await client.get(base.rstrip("/") + "/board.json")).json()
    record = next((c for c in board.get("recent", []) + board.get("live", []) if c.get("call") == call_sid[-6:]),
                  None)
    outcome = (record or {}).get("record") or {}
    timed = [t["first_token_ms"] for t in call.turns if t.get("first_token_ms") is not None]
    result = {"scenario": name, "call": call_sid, "ended_by_agent": call.ended,
              "outcome": outcome.get("kind"), "expected": scenario.get("expect"),
              "on": outcome.get("on"), "amount_cents": outcome.get("amount_cents"),
              "as_expected": as_expected(outcome, scenario),
              "first_token_ms": timed, "turns": call.turns,
              "server_first_word_ms": (record or {}).get("first_word_ms", [])}
    if verbose:
        print(f"  record   {(record or {}).get('collection_status')}  {json.dumps(outcome) if outcome else ''}")
    return result


async def interactive(base: str) -> None:
    call_sid = "CAsim" + format(int(time.time() * 1000), "x")
    ws_url, greeting, custom = await fetch_twiml(base, call_sid, None)
    async with websockets.connect(ws_url) as ws:
        call = Call(ws)
        call.show("agent", greeting)
        await ws.send(json.dumps({"type": "setup", "callSid": call_sid, "from": "+12025550100",
                                  "customParameters": custom}))
        loop = asyncio.get_running_loop()
        while not call.ended:
            line = (await loop.run_in_executor(None, sys.stdin.readline)).strip()
            if not line:
                break
            await call.caller_says(line)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_offline(scenario: dict[str, Any], state_dir: Path) -> tuple[str, Any]:
    """Run the real service in this process with the scripted model, and return its address."""
    import uvicorn

    from .app import create_app
    from .llm import ScriptedModel
    from .records import DemoBook
    from .session import SessionSettings

    port = _free_port()
    settings = Settings(public_url=f"http://127.0.0.1:{port}", allow_unsigned=True)
    book = DemoBook(settings.demo_book, state_dir / "book-state.json")
    model = ScriptedModel(scenario["replies"], first_token_s=0.25, per_token_s=0.02)
    app = create_app(settings, book=book, model=model,
                     session_settings=SessionSettings(silence_s=30, tail_s=0.2, words_per_s=50))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scenarios", nargs="*", default=["all"])
    p.add_argument("--url", default="http://127.0.0.1:8080")
    p.add_argument("--offline", action="store_true", help="run the service here with the scripted model")
    p.add_argument("--interactive", action="store_true")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--out", help="write every turn and timing to this JSON file")
    p.add_argument("--quiet", action="store_true")
    a = p.parse_args(argv)

    if a.interactive:
        asyncio.run(interactive(a.url))
        return 0
    today = datetime.now(timezone.utc).date()
    scenarios = load_scenarios(today)
    names = list(scenarios) if a.scenarios == ["all"] else a.scenarios
    results = []
    for _ in range(a.repeat):
        for name in names:
            if a.offline:
                import tempfile
                with tempfile.TemporaryDirectory() as tmp:
                    base, server = start_offline(scenarios[name], Path(tmp))
                    try:
                        results.append(asyncio.run(run_scenario(base, name, scenarios[name], not a.quiet, 3)))
                    finally:
                        server.should_exit = True
            else:
                results.append(asyncio.run(run_scenario(a.url, name, scenarios[name], not a.quiet)))
    timed = [ms for r in results for ms in r["first_token_ms"]]
    passed = sum(1 for r in results if r["as_expected"])
    print(f"\n{passed} of {len(results)} calls ended with the expected record; "
          f"{sum(1 for r in results if r['ended_by_agent'])} ended by the agent.")
    if timed:
        timed.sort()
        print(f"first text token after the caller's final prompt, {len(timed)} turns: median "
              f"{statistics.median(timed):.0f} ms, fastest {timed[0]:.0f} ms, slowest {timed[-1]:.0f} ms")
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps({"measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                           "results": results}, indent=1))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

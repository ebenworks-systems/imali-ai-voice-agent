"""The web service Twilio talks to.

* ``POST /twiml`` answers an incoming call with ``<Connect><ConversationRelay>``. The welcome greeting is
  built here from the record, so Twilio speaks the balance the moment it answers.
* ``WS /relay`` is the Conversation Relay socket: one ``CallSession`` per call.
* ``GET /board`` shows the record and the live call, for the demo video and for judges.

Every request from Twilio is checked against its ``X-Twilio-Signature`` before anything else happens.
The service only answers calls: there is no code here that dials a number.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import time
from collections import OrderedDict, defaultdict
from datetime import date, datetime
from typing import Any
from xml.sax.saxutils import quoteattr
from zoneinfo import ZoneInfo

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from twilio.request_validator import RequestValidator

from .config import ROOT, Settings
from .llm import ChatModel, OpenAICompatible
from .records import Book, DemoBook, ImaliBook
from .script import opening_line
from .session import CallSession, SessionSettings

log = logging.getLogger("imali_voice.app")

BUSY_TWIML = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Say>The Imali AI demo line is busy. "
              "Please call again in a minute.</Say><Hangup/></Response>")
LIMIT_TWIML = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Say>Thanks for trying the Imali AI demo "
               "line. This number has reached today's call limit.</Say><Hangup/></Response>")
HANGUP_TWIML = "<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Hangup/></Response>"


def make_book(settings: Settings) -> Book:
    if settings.book == "imali":
        if not settings.imali_api_key:
            raise SystemExit("BOOK=imali needs IMALI_API_KEY (a merchant API key with invoices:read)")
        return ImaliBook(settings.imali_api_key, settings.imali_api_url, settings.imali_invoice_id or None,
                         settings.state_path)
    return DemoBook(settings.demo_book, settings.state_path, reset_each_call=True)


def make_model(settings: Settings) -> ChatModel:
    if not (settings.llm_base_url and settings.llm_api_key):
        raise SystemExit("set LLM_BASE_URL and LLM_API_KEY (any OpenAI-compatible chat endpoint)")
    return OpenAICompatible(settings.llm_base_url, settings.llm_api_key, settings.llm_model)


class Calls:
    """Live and recent calls, the concurrency limit and the per-number daily limit."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.live: dict[str, CallSession] = {}
        self.recent: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.pending: dict[str, tuple[float, str, str | None]] = {}   # call sid -> (time, greeting, invoice)
        self._salt = secrets.token_bytes(16)  # numbers are counted by a salted hash, never kept
        self._per_number: dict[tuple[str, date], int] = defaultdict(int)

    def busy(self) -> bool:
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if now - v[0] < 30}
        return len(self.live) + len(self.pending) >= self.settings.max_calls

    def over_daily_limit(self, number: str) -> bool:
        key = (hashlib.sha256(self._salt + number.encode()).hexdigest()[:16], date.today())
        self._per_number[key] += 1
        return self._per_number[key] > self.settings.calls_per_number_per_day

    def finished(self, call_id: str, session: CallSession) -> None:
        self.live.pop(call_id, None)
        self.recent[call_id] = session.summary()
        while len(self.recent) > 10:
            self.recent.popitem(last=False)


def twiml_for(settings: Settings, greeting: str, invoice_id: str) -> str:
    attrs = {"url": settings.ws_url, "welcomeGreeting": greeting, **settings.voice.attributes()}
    attr_text = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items())
    action = quoteattr(settings.public_url.rstrip("/") + "/twiml/after")
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response>"
            f"<Connect action={action}><ConversationRelay {attr_text}>"
            f"<Parameter name=\"invoice_id\" value={quoteattr(invoice_id)}/>"
            "</ConversationRelay></Connect></Response>")


def create_app(settings: Settings | None = None, book: Book | None = None, model: ChatModel | None = None,
               session_settings: SessionSettings | None = None) -> Starlette:
    settings = settings or Settings.from_env()
    book = book or make_book(settings)
    model = model or make_model(settings)
    session_settings = session_settings or SessionSettings(max_call_s=float(settings.max_call_s))
    validator = RequestValidator(settings.twilio_auth_token) if settings.twilio_auth_token else None
    calls = Calls(settings)

    def signed(url: str, params: dict[str, str], signature: str | None) -> bool:
        if validator is None:
            return settings.allow_unsigned
        return bool(signature) and validator.validate(url, params, signature or "")

    async def twiml(request: Request) -> Response:
        form = dict(await request.form())
        url = settings.public_url.rstrip("/") + "/twiml" + (f"?{request.url.query}" if request.url.query else "")
        if not signed(url, {k: str(v) for k, v in form.items()}, request.headers.get("x-twilio-signature")):
            return PlainTextResponse("signature check failed", status_code=403)
        if calls.busy():
            return Response(BUSY_TWIML, media_type="application/xml")
        if calls.over_daily_limit(str(form.get("From", ""))):
            return Response(LIMIT_TWIML, media_type="application/xml")
        call_sid = str(form.get("CallSid", "local"))
        invoice = await book.invoice_for_call(call_sid, request.query_params.get("invoice"))
        today = datetime.now(ZoneInfo(book.business.timezone or "UTC")).date()
        greeting = opening_line(invoice, book.business, today)
        calls.pending[call_sid] = (time.monotonic(), greeting, invoice.id)
        return Response(twiml_for(settings, greeting, invoice.id), media_type="application/xml")

    async def after(request: Request) -> Response:
        form = dict(await request.form())
        url = settings.public_url.rstrip("/") + "/twiml/after"
        if not signed(url, {k: str(v) for k, v in form.items()}, request.headers.get("x-twilio-signature")):
            return PlainTextResponse("signature check failed", status_code=403)
        return Response(HANGUP_TWIML, media_type="application/xml")

    async def relay(ws: WebSocket) -> None:
        signature = ws.headers.get("x-twilio-signature")
        https = settings.public_url.rstrip("/") + "/relay"
        if not (signed(settings.ws_url, {}, signature) or signed(https, {}, signature)):
            await ws.close(code=1008)
            return
        await ws.accept()

        async def send(message: dict[str, Any]) -> None:
            await ws.send_text(json.dumps(message))

        session = CallSession(book=book, model=model, send=send, settings=session_settings)
        call_id = ""
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if msg.get("type") == "setup":
                    call_id = str(msg.get("callSid") or msg.get("sessionId") or "local")
                    pending = calls.pending.pop(call_id, None)
                    if pending:
                        session.greeting = pending[1]
                    calls.live[call_id] = session
                await session.handle(msg)
        except WebSocketDisconnect:
            pass
        finally:
            await session.close()
            if call_id:
                calls.finished(call_id, session)

    async def board(request: Request) -> Response:
        return FileResponse(ROOT / "imali_voice" / "board.html")

    async def board_json(request: Request) -> Response:
        live = [s.summary() for s in calls.live.values()]
        return JSONResponse({"book": book.snapshot(), "live": live, "recent": list(reversed(calls.recent.values()))})

    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True, "live_calls": len(calls.live)})

    app = Starlette(routes=[
        Route("/twiml", twiml, methods=["POST"]),
        Route("/twiml/after", after, methods=["POST"]),
        WebSocketRoute("/relay", relay),
        Route("/board", board),
        Route("/board.json", board_json),
        Route("/health", health),
    ])
    app.state.calls = calls
    app.state.book = book
    return app


def main() -> None:  # pragma: no cover - started by uvicorn in production
    import uvicorn
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")),
                ws_ping_interval=20, proxy_headers=True)


if __name__ == "__main__":  # pragma: no cover
    main()

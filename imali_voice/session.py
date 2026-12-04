"""One phone call: Conversation Relay's messages in, spoken tokens and the record write-back out.

How a turn runs:

1. A ``prompt`` with ``last`` true starts a reply task. The model streams; the control line is read and
   checked first, a valid outcome is written to the book, and then each word goes to Twilio the moment it
   arrives.
2. An ``interrupt`` cancels the reply task at once, and the agent's last message in the history is cut to
   ``utteranceUntilInterrupt``, the words the caller actually heard, ending in a dash. The model then
   answers what the caller said instead of carrying on with what it planned.
3. A ``prompt`` that arrives before the reply was heard at all (the caller added a few words) cancels the
   reply and is folded into the caller's turn, so the agent answers the whole thought once.

Every turn is timed from the moment the caller's final words arrive to the first word sent back.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .llm import ChatModel
from .records import Book, Invoice, Outcome, collection_status
from .script import Action, check_action, opening_line, parse_action, system_prompt, SpeechFilter

log = logging.getLogger("imali_voice.session")

Send = Callable[[dict[str, Any]], Awaitable[None]]

SORRY = "Sorry, I missed that. Could you say it again?"
STILL_THERE = "Are you still there?"


@dataclass
class SessionSettings:
    silence_s: float = 8.0          # quiet time after the agent finishes before it checks in
    max_call_s: float = 300.0       # the demo line ends every call by five minutes
    words_per_s: float = 2.6        # used to guess when spoken words have finished playing
    tail_s: float = 1.0             # extra wait before ending, so the goodbye is never cut


def speech_seconds(text: str, settings: SessionSettings) -> float:
    return len(text.split()) / settings.words_per_s


def mask_number(number: str | None) -> str:
    """A caller's number is never shown or stored whole: '+1 *** *** **42'."""
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    if len(digits) < 4:
        return "hidden"
    return "*** *** **" + digits[-2:]


@dataclass
class Turn:
    number: int
    caller: str
    agent: str = ""
    model_first_token_ms: float | None = None
    provider: str | None = None             # which provider the gateway used for this reply
    finish: str | None = None               # why the model stopped: "stop", or "length" at the token cap
    first_word_ms: float | None = None
    reply_ms: float | None = None
    outcome: str | None = None
    interrupted_after: str | None = None
    cancelled: bool = False
    fixed_reply: bool = False


@dataclass
class CallSession:
    book: Book
    model: ChatModel
    send: Send
    settings: SessionSettings = field(default_factory=SessionSettings)
    clock: Callable[[], float] = time.monotonic
    today_fn: Callable[[str], date] | None = None
    greeting: str | None = None

    call_id: str = ""
    caller: str = "hidden"
    invoice: Invoice | None = None
    current: dict[str, Any] | None = None
    history: list[dict[str, str]] = field(default_factory=list)
    turns: list[Turn] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    ended: bool = False
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def __post_init__(self) -> None:
        self._reply_task: asyncio.Task[None] | None = None
        self._silence_task: asyncio.Task[None] | None = None
        self._watchdog: asyncio.Task[None] | None = None
        self._end_task: asyncio.Task[None] | None = None
        self._spoke_this_reply = False
        self._silence_checks = 0
        self._t0 = self.clock()

    # ------------------------------------------------------------------ messages from Twilio
    async def handle(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "setup":
            await self._on_setup(msg)
        elif kind == "prompt":
            if msg.get("last", True):
                await self._on_prompt(str(msg.get("voicePrompt") or ""))
        elif kind == "interrupt":
            await self._on_interrupt(msg)
        elif kind == "dtmf":
            await self._on_prompt(f"(pressed {msg.get('digit', '')} on the keypad)")
        elif kind == "error":
            self._event("error", str(msg.get("description", ""))[:300])
        # "info" and anything new are ignored on purpose.

    @property
    def today(self) -> date:
        if self.today_fn:
            return self.today_fn(self.book.business.timezone)
        return datetime.now(ZoneInfo(self.book.business.timezone or "UTC")).date()

    async def _on_setup(self, msg: dict[str, Any]) -> None:
        self.call_id = str(msg.get("callSid") or msg.get("sessionId") or "local")
        self.caller = mask_number(msg.get("from"))
        params = msg.get("customParameters") or {}
        self.invoice = await self.book.invoice_for_call(self.call_id, params.get("invoice_id"))
        greeting = self.greeting or opening_line(self.invoice, self.book.business, self.today)
        self.history = [{"role": "assistant", "content": greeting}]
        self._event("agent", greeting, fixed=True)
        self._watchdog = asyncio.create_task(self._end_at_limit())
        self._arm_silence(speech_seconds(greeting, self.settings))

    async def _on_prompt(self, text: str) -> None:
        text = text.strip()
        if not text or self.ended:
            return
        self._cancel(self._silence_task)
        self._silence_checks = 0
        self._event("caller", text)
        running = self._reply_task is not None and not self._reply_task.done()
        if running:
            await self._stop_reply()
        if running and not self._spoke_this_reply and self.history and self.history[-1]["role"] == "user":
            # The caller added words before hearing any reply: answer the whole thought once.
            self.history[-1]["content"] += " " + text
            if self.turns:
                self.turns[-1].cancelled = True
        else:
            self.history.append({"role": "user", "content": text})
        caller_turn = self.history[-1]["content"]
        turn = Turn(number=len(self.turns) + 1, caller=caller_turn)
        self.turns.append(turn)
        self._reply_task = asyncio.create_task(self._reply(turn, self.clock()))

    async def _on_interrupt(self, msg: dict[str, Any]) -> None:
        heard = str(msg.get("utteranceUntilInterrupt") or "").strip()
        await self._stop_reply()
        self._cancel(self._silence_task)
        # Cut the agent's last message to what the caller heard. If they heard none of it, drop it.
        for i in range(len(self.history) - 1, -1, -1):
            if self.history[i]["role"] == "assistant":
                if heard:
                    self.history[i]["content"] = heard + " —"
                else:
                    del self.history[i]
                break
        if self.turns and not self.turns[-1].cancelled:
            self.turns[-1].interrupted_after = heard
        self._event("interrupt", heard, after_ms=msg.get("durationUntilInterruptMs"))

    # ------------------------------------------------------------------ one reply
    async def _reply(self, turn: Turn, t0: float) -> None:
        assert self.invoice is not None
        self._spoke_this_reply = False
        messages = [{"role": "system", "content": system_prompt(self.invoice, self.book.business, self.today,
                                                                 self.current)}] + self.history
        buffer = ""
        reading_action = True
        end_after = False
        held: str | None = None
        sent_any = False
        message: dict[str, str] | None = None
        speech = SpeechFilter()

        async def speak(token: str, last: bool) -> None:
            nonlocal sent_any, message
            if not sent_any:
                turn.first_word_ms = (self.clock() - t0) * 1000
                self._spoke_this_reply = True
                message = {"role": "assistant", "content": ""}
                self.history.append(message)
            sent_any = True
            await self.send({"type": "text", "token": token, "last": last})
            assert message is not None
            message["content"] += token
            turn.agent = message["content"]

        try:
            stream = self.model.stream(messages)
            async for piece in stream:
                if turn.model_first_token_ms is None:
                    turn.model_first_token_ms = (self.clock() - t0) * 1000
                    turn.provider = getattr(self.model, "last_provider", None)
                if reading_action:
                    buffer += piece
                    if "\n" not in buffer and len(buffer) < 400:
                        continue
                    first, newline, rest = buffer.partition("\n")
                    action = parse_action(first)
                    if action is None:
                        action, rest = Action(), buffer
                    reading_action = False
                    checked = check_action(action, self.invoice, self.today, self.call_id)
                    if checked.clarify:
                        with contextlib.suppress(Exception):
                            await stream.aclose()  # type: ignore[attr-defined]
                        await self._say(checked.clarify, turn, t0)
                        return
                    if checked.outcome is not None:
                        await self._record(checked.outcome, turn)
                    end_after = checked.end
                    piece = rest.lstrip()
                piece = speech.feed(piece)
                if not piece:
                    continue
                if not sent_any:
                    await speak(piece, last=False)
                    continue
                if held is not None:
                    await speak(held, last=False)
                held = piece
            turn.finish = getattr(self.model, "last_finish", None)
            if reading_action:
                # The stream ended before any newline: the reply was one line, a control line or speech.
                action = parse_action(buffer)
                if action is None:
                    if buffer.strip():
                        await speak(buffer.strip(), last=True)
                    else:
                        await self._say(SORRY, turn, t0)
                        return
                else:
                    checked = check_action(action, self.invoice, self.today, self.call_id)
                    if checked.outcome is not None:
                        await self._record(checked.outcome, turn)
                    await self._say(checked.clarify or self._ack(turn.outcome), turn, t0)
                    if checked.end and not checked.clarify:
                        self._finish_after(self.settings.tail_s + 2)
                    return
            elif (final := (held or "") + speech.flush()).strip() or sent_any:
                await speak(final or " ", last=True)
            else:
                # A control line with no words after it.
                await self._say(self._ack(turn.outcome), turn, t0)
                if end_after:
                    self._finish_after(self.settings.tail_s + 2)
                return
        except asyncio.CancelledError:
            turn.cancelled = turn.cancelled or not sent_any
            raise
        except Exception as e:  # the gateway or the socket failed: say something rather than go silent
            log.warning("reply failed: %s", type(e).__name__)
            self._event("error", f"reply failed: {type(e).__name__}")
            if not sent_any:
                with contextlib.suppress(Exception):
                    await self._say(SORRY, turn, t0)
            return
        turn.reply_ms = (self.clock() - t0) * 1000
        self._event("agent", turn.agent, first_word_ms=round(turn.first_word_ms or 0),
                    model_first_token_ms=round(turn.model_first_token_ms or 0), finish=turn.finish)
        if end_after:
            self._finish_after(speech_seconds(turn.agent, self.settings) + self.settings.tail_s)
        else:
            self._arm_silence(speech_seconds(turn.agent, self.settings))

    async def _record(self, outcome: Outcome, turn: Turn) -> None:
        assert self.invoice is not None
        self.current = await self.book.record_outcome(self.invoice.id, outcome)
        turn.outcome = outcome.kind
        self._event("outcome", collection_status(self.current), record=self.current)

    def _ack(self, outcome: str | None) -> str:
        owner = self.book.business.owner
        return {"confirmed": "Thank you, I've noted that.", "declined": "Thank you for letting me know.",
                "disputed": f"Thank you, I'll pass that to {owner}.",
                "callback": f"Okay, {owner} will call you back.",
                "wrong_person": "Sorry to bother you. Goodbye."}.get(outcome or "", SORRY)

    async def _say(self, text: str, turn: Turn | None = None, t0: float | None = None) -> None:
        """A fixed line that does not come from the model."""
        if turn is not None and t0 is not None and turn.first_word_ms is None:
            turn.first_word_ms = (self.clock() - t0) * 1000
            turn.fixed_reply = True
        await self.send({"type": "text", "token": text, "last": True})
        self.history.append({"role": "assistant", "content": text})
        self._spoke_this_reply = True
        if turn is not None:
            turn.agent = text
            turn.reply_ms = turn.first_word_ms
        self._event("agent", text, fixed=True)
        self._arm_silence(speech_seconds(text, self.settings))

    async def _stop_reply(self) -> None:
        task = self._reply_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    # ------------------------------------------------------------------ silence, limits and the end
    def _arm_silence(self, speaking_s: float) -> None:
        self._cancel(self._silence_task)
        if not self.ended:
            self._silence_task = asyncio.create_task(self._silence(speaking_s + self.settings.silence_s))

    async def _silence(self, wait_s: float) -> None:
        await asyncio.sleep(wait_s)
        if self.ended or (self._reply_task is not None and not self._reply_task.done()):
            return
        self._silence_checks += 1
        if self._silence_checks == 1:
            await self._say(STILL_THERE)
            return
        owner = self.book.business.owner
        await self._goodbye(f"I'll let you go for now. {owner} will follow up. Goodbye.")

    async def _end_at_limit(self) -> None:
        await asyncio.sleep(self.settings.max_call_s)
        if not self.ended:
            await self._stop_reply()
            await self._goodbye(f"I need to let you go now. {self.book.business.owner} will follow up. Goodbye.")

    async def _goodbye(self, text: str) -> None:
        await self.send({"type": "text", "token": text, "last": True})
        self.history.append({"role": "assistant", "content": text})
        self._event("agent", text, fixed=True)
        self._finish_after(speech_seconds(text, self.settings) + self.settings.tail_s)

    def _finish_after(self, wait_s: float) -> None:
        self._cancel(self._silence_task)
        if self._end_task is None:
            self._end_task = asyncio.create_task(self._finish(wait_s))

    async def _finish(self, wait_s: float) -> None:
        await asyncio.sleep(wait_s)
        if self.ended:
            return
        self.ended = True
        handoff = {"reasonCode": "call-complete", "outcome": (self.current or {}).get("kind")}
        with contextlib.suppress(Exception):
            await self.send({"type": "end", "handoffData": json.dumps(handoff)})
        self._event("end", collection_status(self.current))

    async def close(self) -> None:
        self.ended = True
        for task in (self._reply_task, self._silence_task, self._watchdog, self._end_task):
            self._cancel(task)

    @staticmethod
    def _cancel(task: asyncio.Task[None] | None) -> None:
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    # ------------------------------------------------------------------ the live board
    def _event(self, kind: str, text: str, **extra: Any) -> None:
        self.events.append({"t_ms": round((self.clock() - self._t0) * 1000), "kind": kind, "text": text,
                            **extra})
        self.events = self.events[-200:]

    def summary(self) -> dict[str, Any]:
        timed = [t.first_word_ms for t in self.turns if t.first_word_ms is not None and not t.fixed_reply]
        return {
            "call": self.call_id[-6:] if self.call_id else "",
            "caller": self.caller,
            "started_at": self.started_at,
            "ended": self.ended,
            "invoice": self.invoice.invoice_number if self.invoice else None,
            "collection_status": collection_status(self.current),
            "record": self.current,
            "turns": [t.__dict__ for t in self.turns],
            "first_word_ms": timed,
            "events": self.events,
        }

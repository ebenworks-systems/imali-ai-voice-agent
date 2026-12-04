"""What the agent says first, what the model is told, and how its decisions are checked.

The opening line is built from the record, not by the model: Twilio speaks it as the welcome greeting the
moment it answers, so the caller hears the exact balance with no model wait.

Every model reply begins with one control line, ``ACTION {json}``, and the spoken words follow it. The
session reads the control line before a single word goes to Twilio, checks it against the record, writes a
valid outcome to the book, and only then lets the words through. A control line that fails the check is
never acted on, and the caller hears a fixed question instead.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from .records import OUTCOME_KINDS, Business, Invoice, Outcome
from .speech import date_words, duration_words, invoice_words, money_words, number_words

LONGEST_PROMISE_DAYS = 60
CLARIFY_DATE = "Which day will you be able to pay it?"
CLARIFY_FAR = "That's quite far off. Could you manage an earlier day?"


def overdue_days(invoice: Invoice, today: date) -> int:
    if not invoice.due_date:
        return 0
    return max((today - invoice.due_date).days, 0)


def opening_line(invoice: Invoice, business: Business, today: date) -> str:
    """The welcome greeting: who is speaking, the balance, the due date and one question."""
    balance = money_words(invoice.balance_cents, invoice.currency)
    parts = [f"Hi {invoice.first_name}, this is Imali AI calling for {business.name}."]
    if invoice.paid_cents:
        parts.append(f"Thank you for the {money_words(invoice.paid_cents, invoice.currency)} you've paid; "
                     f"{balance} is still open on {invoice_words(invoice.invoice_number)}.")
    else:
        parts.append(f"I'm calling about {invoice_words(invoice.invoice_number)} for {balance}.")
    if invoice.due_date:
        parts.append(f"It was due on {date_words(invoice.due_date, today)}.")
    parts.append("Are you able to pay it this week?")
    return " ".join(parts)


def calendar_line(today: date, days: int = 14) -> str:
    """The days ahead with their dates, so the model never has to work out which date "Friday" is."""
    out = []
    for i in range(days + 1):
        d = today + timedelta(days=i)
        label = "today" if i == 0 else "tomorrow" if i == 1 else d.strftime("%A")
        out.append(f"{label} {d.isoformat()}")
    return ", ".join(out)


def _line_words(invoice: Invoice) -> str:
    out = []
    for line in invoice.lines:
        try:
            qty = number_words(int(float(line.quantity)))
        except ValueError:
            qty = line.quantity
        out.append(f"{qty} of {line.description} at {money_words(line.unit_price_cents, invoice.currency)} each")
    return "; ".join(out) or "no item list on this invoice"


def system_prompt(invoice: Invoice, business: Business, today: date, current: dict[str, Any] | None) -> str:
    """Short on purpose: a smaller prompt reaches the first spoken word sooner."""
    days = overdue_days(invoice, today)
    owed = money_words(invoice.balance_cents, invoice.currency)
    facts = [
        f"Today is {date_words(today)} ({today.isoformat()}).",
        "The next two weeks: " + calendar_line(today) + ".",
        f"Shop: {business.name}. Owner: {business.owner}. How to pay: {business.how_to_pay}.",
        f"Customer: {invoice.client_name}.",
        f"Invoice: {invoice_words(invoice.invoice_number)} ({invoice.invoice_number}), issued "
        f"{date_words(invoice.issue_date)}.",
        f"Items: {_line_words(invoice)}.",
        f"Total: {money_words(invoice.total_cents, invoice.currency)}. Already paid: "
        f"{money_words(invoice.paid_cents, invoice.currency) if invoice.paid_cents else 'nothing'}. "
        f"Still owed: {owed} ({invoice.balance_cents} cents).",
    ]
    if invoice.due_date:
        facts.append(f"Due: {date_words(invoice.due_date)} ({invoice.due_date.isoformat()}), "
                     f"{duration_words(days)} ago." if days else
                     f"Due: {date_words(invoice.due_date)} ({invoice.due_date.isoformat()}).")
    if current:
        facts.append(f"Already agreed on this call: {json.dumps(current, default=str)}.")
    rules = f"""You are Imali AI, the voice assistant of {business.name}, on a live phone call with {invoice.client_name} about money they owe. You opened the call by stating the balance and asking if they can pay this week.

Facts from the shop's records (the only facts you may state):
{chr(10).join('- ' + f for f in facts)}

How to speak:
- One or two short sentences, under 30 words. Warm, calm and plain, like a person from the shop.
- Put the most useful words first: the answer, then at most one question.
- Say amounts and dates in words exactly as the facts give them. No digits, symbols, lists or markdown.
- If your last message ends with a dash, the caller cut you off there: answer what they said, do not repeat yourself.
- Never pressure, threaten or mention penalties, credit scores or legal action. Do not give financial advice.
- If they ask something the facts do not answer, say {business.owner} will follow up on it.
- If the caller says they are not {invoice.client_name}, apologise, share nothing more about the invoice and say goodbye.

Your goal: agree a day to pay what is still owed, or learn that they decline, dispute it or want a call back. If they say yes without a day, ask which day. A part payment is fine: agree the amount and the day.
When something is agreed, say it back in one sentence (the amount and the day in words) and ask if there is anything else. Do not say goodbye until the caller has nothing more; then say goodbye in a few words.
Work out dates from the two-week list: "Friday" means the next Friday on it, "month end" the last day of this month.

Every reply starts with one control line, then your spoken words on the next line:
ACTION {{"outcome": "none"}}
Use "none" unless the caller has just agreed something new. The other outcomes:
ACTION {{"outcome": "confirmed", "date": "YYYY-MM-DD", "amount_cents": {invoice.balance_cents}}}  (amount_cents defaults to everything still owed)
ACTION {{"outcome": "declined", "note": "their reason in a few words"}}
ACTION {{"outcome": "disputed", "note": "what they dispute"}}
ACTION {{"outcome": "callback", "date": "YYYY-MM-DD or null", "note": "why"}}
ACTION {{"outcome": "wrong_person"}}
Add "end": true only in the reply where you say goodbye. Never speak the control line or mention it."""
    return rules


@dataclass
class Action:
    outcome: str = "none"
    on: date | None = None
    amount_cents: int | None = None
    note: str = ""
    end: bool = False
    readable: bool = True


_ACTION_RE = re.compile(r"^\s*`*\s*ACTION\s*:?\s*(\{.*\})\s*`*\s*$", re.IGNORECASE)
_ACTION_START = re.compile(r"^\s*`*\s*ACTION\s*:?\s*(\{|$)")


def looks_like_action(text: str) -> bool:
    """True when text starts like a control line, finished or not. Such text is never spoken."""
    return bool(_ACTION_START.match(text))


class SpeechFilter:
    """Passes the model's words through and drops any later line that is a control line.

    The model is told to write one control line, first. Now and then it writes a second one later in the
    reply, or the token cap cuts one off. Text at the start of a line is held until it is clearly not
    ``ACTION`` (at most six letters), so a caller never hears a control line read out.
    """

    def __init__(self) -> None:
        self._held = ""
        self._at_line_start = True
        self._dropping = False

    def feed(self, piece: str) -> str:
        out: list[str] = []
        for ch in piece:
            if self._dropping:
                if ch == "\n":
                    self._dropping, self._at_line_start = False, True
                continue
            if not self._at_line_start:
                out.append(ch)
                self._at_line_start = ch == "\n"
                continue
            self._held += ch
            if ch == "\n":
                out.append(self._held)
                self._held = ""
                continue
            word = self._held.lstrip(" \t`")
            if not word or "ACTION".startswith(word):
                continue                        # could still become a control line: keep holding
            if word.startswith("ACTION") and not word[6].isalnum():
                self._held, self._dropping = "", True   # a control line (a word such as ACTIONS is speech)
                continue
            out.append(self._held)
            self._held, self._at_line_start = "", False
        return "".join(out)

    def flush(self) -> str:
        """What is still held when the reply ends. A cut-off start of a control line is dropped."""
        held, self._held = self._held, ""
        if self._dropping or looks_like_action(held):
            return ""
        word = held.lstrip(" \t`")
        return "" if len(word) >= 3 and "ACTION".startswith(word) else held


def parse_action(line: str) -> Action | None:
    """The control line, or None when the line is not one (the model forgot it: the line is speech).

    A line that starts like a control line but is cut off or broken is an unreadable action, never speech.
    """
    m = _ACTION_RE.match(line)
    if not m:
        return Action(readable=False) if looks_like_action(line) else None
    try:
        raw = json.loads(m.group(1))
    except json.JSONDecodeError:
        return Action(readable=False)
    if not isinstance(raw, dict):
        return Action(readable=False)
    outcome = str(raw.get("outcome") or "none").strip().lower()
    on = None
    if raw.get("date") not in (None, "", "null"):
        try:
            on = date.fromisoformat(str(raw["date"])[:10])
        except ValueError:
            on = None
    amount = raw.get("amount_cents")
    try:
        amount = int(amount) if amount not in (None, "") else None
    except (TypeError, ValueError):
        amount = None
    note = str(raw.get("note") or "")[:200]
    return Action(outcome=outcome, on=on, amount_cents=amount, note=note, end=bool(raw.get("end")))


@dataclass
class Checked:
    outcome: Outcome | None
    end: bool
    clarify: str | None = None


def check_action(action: Action, invoice: Invoice, today: date, call_id: str) -> Checked:
    """Turn a control line into an outcome the book may record, or a question to ask instead."""
    kind = action.outcome
    if kind == "none" or not action.readable:
        return Checked(None, action.end if action.readable else False)
    if kind not in OUTCOME_KINDS:
        return Checked(None, False)
    if kind == "confirmed":
        if action.on is None or action.on < today:
            return Checked(None, False, CLARIFY_DATE)
        if action.on > today + timedelta(days=LONGEST_PROMISE_DAYS):
            return Checked(None, False, CLARIFY_FAR)
        amount = action.amount_cents
        if amount is None or amount <= 0 or amount > invoice.balance_cents:
            amount = invoice.balance_cents
        return Checked(Outcome(kind="confirmed", call_id=call_id, amount_cents=amount, on=action.on,
                               note=action.note), action.end)
    on = action.on if kind == "callback" and action.on and action.on >= today else None
    return Checked(Outcome(kind=kind, call_id=call_id, on=on, note=action.note), action.end)  # type: ignore[arg-type]

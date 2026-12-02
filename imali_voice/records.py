"""The records the call reads and writes back to.

An invoice here has the field names of Imali AI's merchant API (``GET /api/v1/merchant/invoices``,
documented at https://imali-ai.ebenworks.co/developers/). Two books are provided:

* ``DemoBook`` reads an invented shop from a JSON file and keeps every call's outcome on the invoice it
  was about. It is the default, and the only book the public demo number uses.
* ``ImaliBook`` reads the business and an overdue invoice from a live Imali AI business through the
  merchant API. That API only reads, so the outcome of each call is kept in this service's own log
  beside the invoice, exactly as ``DemoBook`` keeps it.

The model never writes here. The call session validates what the caller agreed to and calls
``record_outcome`` itself.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx

OutcomeKind = Literal["confirmed", "declined", "disputed", "callback", "wrong_person"]
OUTCOME_KINDS: tuple[str, ...] = ("confirmed", "declined", "disputed", "callback", "wrong_person")


@dataclass(frozen=True)
class Line:
    description: str
    quantity: str
    unit_price_cents: int


@dataclass(frozen=True)
class Invoice:
    id: str
    invoice_number: str
    status: str
    client_name: str
    currency: str
    total_cents: int
    issue_date: date
    due_date: date | None
    lines: tuple[Line, ...]
    paid_cents: int = 0
    client_phone: str | None = None

    @property
    def balance_cents(self) -> int:
        return max(self.total_cents - self.paid_cents, 0)

    @property
    def first_name(self) -> str:
        return self.client_name.split()[0] if self.client_name.strip() else self.client_name

    @classmethod
    def from_api(cls, row: dict[str, Any]) -> Invoice:
        return cls(
            id=str(row["id"]), invoice_number=str(row["invoice_number"]), status=str(row["status"]),
            client_name=str(row["client_name"]), currency=str(row["currency"]).upper(),
            total_cents=int(row["total_cents"]), paid_cents=int(row.get("paid_cents") or 0),
            issue_date=date.fromisoformat(str(row["issue_date"])[:10]),
            due_date=date.fromisoformat(str(row["due_date"])[:10]) if row.get("due_date") else None,
            lines=tuple(Line(str(x.get("description", "")), str(x.get("quantity", "1")),
                             int(x.get("unit_price_cents", 0) or 0)) for x in row.get("lines") or []),
            client_phone=row.get("client_phone"),
        )


@dataclass(frozen=True)
class Business:
    name: str
    owner: str
    default_currency: str
    timezone: str = "UTC"
    how_to_pay: str = "using the details on the invoice"


@dataclass
class Outcome:
    kind: OutcomeKind
    call_id: str
    amount_cents: int | None = None
    on: date | None = None
    note: str = ""
    at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_json(self) -> dict[str, Any]:
        out = asdict(self)
        out["on"] = self.on.isoformat() if self.on else None
        out["at"] = self.at.isoformat(timespec="seconds")
        return out


class Book(Protocol):
    business: Business

    async def invoice_for_call(self, call_id: str, invoice_id: str | None = None) -> Invoice: ...

    async def record_outcome(self, invoice_id: str, outcome: Outcome) -> dict[str, Any]: ...

    def snapshot(self) -> dict[str, Any]: ...


class _Collections:
    """The collection state kept beside each invoice: the current outcome and every earlier one."""

    def __init__(self, state_path: Path | None) -> None:
        self.state_path = state_path
        self.current: dict[str, dict[str, Any] | None] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self._lock = asyncio.Lock()
        if state_path and state_path.exists():
            saved = json.loads(state_path.read_text())
            self.current = saved.get("current", {})
            self.history = saved.get("history", {})

    def reset_current(self, invoice_id: str) -> None:
        self.current[invoice_id] = None

    async def record(self, invoice_id: str, outcome: Outcome) -> dict[str, Any]:
        async with self._lock:
            row = outcome.to_json()
            self.current[invoice_id] = row
            self.history.setdefault(invoice_id, []).append(row)
            self.history[invoice_id] = self.history[invoice_id][-50:]
            self._save()
            return row

    def _save(self) -> None:
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"current": self.current, "history": self.history}, indent=1)
        fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, prefix=".book-", suffix=".json")
        with os.fdopen(fd, "w") as f:
            f.write(body)
        os.replace(tmp, self.state_path)


def collection_status(current: dict[str, Any] | None) -> str:
    """What the shop owner sees on the invoice after the call."""
    if not current:
        return "no answer yet"
    return {"confirmed": "promised to pay", "declined": "declined to pay", "disputed": "disputed",
            "callback": "asked for a call back", "wrong_person": "wrong person"}[current["kind"]]


class DemoBook:
    """An invented shop read from JSON. ``reset_each_call`` starts every call from the invoice as seeded,
    so each judge hears the same opening; the outcomes of earlier calls stay in the history."""

    def __init__(self, path: Path, state_path: Path | None = None, reset_each_call: bool = True) -> None:
        raw = json.loads(Path(path).read_text())
        b = raw["business"]
        self.business = Business(name=b["name"], owner=b["owner"], default_currency=b["default_currency"],
                                 timezone=b.get("timezone", "UTC"), how_to_pay=b.get("how_to_pay", ""))
        self.invoices = {row["id"]: Invoice.from_api(row) for row in raw["invoices"]}
        self.default_invoice = raw.get("default_invoice") or next(iter(self.invoices))
        self.reset_each_call = reset_each_call
        self.collections = _Collections(state_path)
        self.calls: dict[str, str] = {}

    async def invoice_for_call(self, call_id: str, invoice_id: str | None = None) -> Invoice:
        chosen = invoice_id if invoice_id in self.invoices else self.default_invoice
        if self.reset_each_call:
            self.collections.reset_current(chosen)
        self.calls[call_id] = chosen
        return self.invoices[chosen]

    async def record_outcome(self, invoice_id: str, outcome: Outcome) -> dict[str, Any]:
        if invoice_id not in self.invoices:
            raise KeyError(invoice_id)
        return await self.collections.record(invoice_id, outcome)

    def snapshot(self) -> dict[str, Any]:
        return _snapshot(self.business, self.invoices, self.collections)


class ImaliBook:
    """A live Imali AI business read through its merchant API, with outcomes kept in this service's log.

    Point it at a business that holds only invented customers: the hackathon build never reads a real
    customer's record."""

    def __init__(self, api_key: str, base_url: str = "https://imali-api.ebenworks.co",
                 invoice_id: str | None = None, state_path: Path | None = None,
                 client: httpx.AsyncClient | None = None, owner: str = "the owner",
                 how_to_pay: str = "using the details on the invoice") -> None:
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=10.0)
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._invoice_id = invoice_id
        self._owner = owner
        self._how_to_pay = how_to_pay
        self.business = Business(name="", owner=owner, default_currency="ZAR")
        self.invoices: dict[str, Invoice] = {}
        self.collections = _Collections(state_path)

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        r = await self._client.get(path, headers=self._headers, params=params or None)
        r.raise_for_status()
        return r.json()

    async def invoice_for_call(self, call_id: str, invoice_id: str | None = None) -> Invoice:
        biz = await self._get("/api/v1/merchant/business")
        self.business = Business(name=biz["name"], owner=self._owner, default_currency=biz["default_currency"],
                                 how_to_pay=self._how_to_pay)
        wanted = invoice_id or self._invoice_id
        if wanted:
            inv = Invoice.from_api(await self._get(f"/api/v1/merchant/invoices/{wanted}"))
        else:
            page = await self._get("/api/v1/merchant/invoices", status="overdue", limit=1)
            if not page["data"]:
                raise LookupError("the business has no overdue invoice")
            inv = Invoice.from_api(page["data"][0])
        self.invoices[inv.id] = inv
        self.collections.reset_current(inv.id)
        return inv

    async def record_outcome(self, invoice_id: str, outcome: Outcome) -> dict[str, Any]:
        return await self.collections.record(invoice_id, outcome)

    def snapshot(self) -> dict[str, Any]:
        return _snapshot(self.business, self.invoices, self.collections)


def _snapshot(business: Business, invoices: dict[str, Invoice], collections: _Collections) -> dict[str, Any]:
    rows = []
    for inv in invoices.values():
        current = copy.deepcopy(collections.current.get(inv.id))
        rows.append({
            "id": inv.id, "invoice_number": inv.invoice_number, "client_name": inv.client_name,
            "currency": inv.currency, "total_cents": inv.total_cents, "balance_cents": inv.balance_cents,
            "due_date": inv.due_date.isoformat() if inv.due_date else None, "status": inv.status,
            "collection": current, "collection_status": collection_status(current),
            "history": copy.deepcopy(collections.history.get(inv.id, [])[-10:]),
        })
    return {"business": business.name, "invoices": rows}

import asyncio
from datetime import date
from pathlib import Path

import pytest

from imali_voice.llm import ScriptedModel
from imali_voice.records import DemoBook
from imali_voice.session import CallSession, SessionSettings, mask_number

BOOK = Path(__file__).resolve().parent.parent / "data" / "demo_book.json"
TODAY = date(2026, 12, 2)
FRIDAY = "2026-12-04"


def make(replies, tmp_path, **model_kw):
    sent = []

    async def send(msg):
        sent.append(msg)

    book = DemoBook(BOOK, tmp_path / "state.json")
    model = ScriptedModel(replies, **model_kw)
    session = CallSession(book=book, model=model, send=send, today_fn=lambda tz: TODAY,
                          settings=SessionSettings(silence_s=60, tail_s=0.0, words_per_s=1000))
    return session, sent, book, model


async def setup(session):
    await session.handle({"type": "setup", "callSid": "CA0000000000000000000000000000test", "from": "+12025550142",
                          "customParameters": {"invoice_id": "inv-sipho-0042"}})


async def settle(session):
    for _ in range(50):
        await asyncio.sleep(0.01)
        if session._reply_task is None or session._reply_task.done():
            return


def spoken(sent):
    return "".join(m["token"] for m in sent if m["type"] == "text")


@pytest.mark.asyncio
async def test_a_confirmed_promise_is_written_to_the_record_and_the_control_line_is_never_spoken(tmp_path):
    session, sent, book, _ = make([
        f'ACTION {{"outcome": "confirmed", "date": "{FRIDAY}", "amount_cents": 124000}}\nThank you, Sipho. Friday is noted.',
    ], tmp_path)
    await setup(session)
    await session.handle({"type": "prompt", "voicePrompt": "I can pay it all on Friday.", "last": True})
    await settle(session)
    assert spoken(sent) == "Thank you, Sipho. Friday is noted."
    assert "ACTION" not in spoken(sent)
    assert [m["last"] for m in sent if m["type"] == "text"][-1] is True
    rec = book.snapshot()["invoices"][0]
    assert rec["collection"]["kind"] == "confirmed" and rec["collection"]["on"] == FRIDAY
    assert rec["collection_status"] == "promised to pay"
    assert (tmp_path / "state.json").exists()
    assert session.turns[0].first_word_ms is not None


@pytest.mark.asyncio
async def test_an_interruption_stops_the_reply_and_keeps_only_what_the_caller_heard(tmp_path):
    long_reply = "ACTION {\"outcome\": \"none\"}\n" + " ".join(f"word{i}" for i in range(60))
    session, sent, _, model = make([long_reply, 'ACTION {"outcome": "none"}\nOh, I see.'], tmp_path,
                                   per_token_s=0.01)
    await setup(session)
    await session.handle({"type": "prompt", "voicePrompt": "What is it for?", "last": True})
    await asyncio.sleep(0.08)
    await session.handle({"type": "interrupt", "utteranceUntilInterrupt": "word0 word1 word2",
                          "durationUntilInterruptMs": 900})
    tokens_at_interrupt = len(sent)
    await asyncio.sleep(0.1)
    assert len(sent) == tokens_at_interrupt, "no tokens may follow an interrupt"
    assert session.history[-1] == {"role": "assistant", "content": "word0 word1 word2 —"}
    await session.handle({"type": "prompt", "voicePrompt": "I paid half already.", "last": True})
    await settle(session)
    second_call = model.seen[1]
    assert {"role": "assistant", "content": "word0 word1 word2 —"} in second_call
    assert second_call[-1] == {"role": "user", "content": "I paid half already."}
    assert session.turns[0].interrupted_after == "word0 word1 word2"


@pytest.mark.asyncio
async def test_words_added_before_any_reply_is_heard_are_answered_once(tmp_path):
    session, sent, _, model = make(['ACTION {"outcome": "none"}\nWhich day?',
                                    'ACTION {"outcome": "none"}\nFriday, thank you.'], tmp_path, first_token_s=0.2)
    await setup(session)
    await session.handle({"type": "prompt", "voicePrompt": "Yes I can pay.", "last": True})
    await asyncio.sleep(0.02)
    await session.handle({"type": "prompt", "voicePrompt": "On Friday.", "last": True})
    await settle(session)
    await asyncio.sleep(0.3)
    assert spoken(sent) == "Friday, thank you."
    assert model.seen[1][-1] == {"role": "user", "content": "Yes I can pay. On Friday."}
    assert session.turns[0].cancelled


@pytest.mark.asyncio
async def test_a_promise_without_a_day_is_not_written_and_the_agent_asks_for_the_day(tmp_path):
    session, sent, book, _ = make(['ACTION {"outcome": "confirmed"}\nGreat, noted!'], tmp_path)
    await setup(session)
    await session.handle({"type": "prompt", "voicePrompt": "Yes I'll pay.", "last": True})
    await settle(session)
    assert spoken(sent) == "Which day will you be able to pay it?"
    assert book.snapshot()["invoices"][0]["collection"] is None


@pytest.mark.asyncio
async def test_goodbye_ends_the_session_after_the_words(tmp_path):
    session, sent, _, _ = make(['ACTION {"outcome": "declined", "note": "no money", "end": true}\nI understand. Goodbye.'],
                               tmp_path)
    await setup(session)
    await session.handle({"type": "prompt", "voicePrompt": "No, I won't pay.", "last": True})
    await settle(session)
    await asyncio.sleep(0.05)
    assert sent[-1]["type"] == "end"
    assert '"outcome": "declined"' in sent[-1]["handoffData"]
    assert session.ended


@pytest.mark.asyncio
async def test_a_failed_model_call_gets_a_spoken_apology_not_silence(tmp_path):
    class Broken:
        async def stream(self, messages):
            raise RuntimeError("gateway down")
            yield ""  # pragma: no cover

    sent = []

    async def send(m):
        sent.append(m)

    session = CallSession(book=DemoBook(BOOK, None), model=Broken(), send=send, today_fn=lambda tz: TODAY,
                          settings=SessionSettings(silence_s=60))
    await setup(session)
    await session.handle({"type": "prompt", "voicePrompt": "Hello?", "last": True})
    await settle(session)
    assert spoken(sent) == "Sorry, I missed that. Could you say it again?"


@pytest.mark.asyncio
async def test_silence_gets_one_check_then_a_goodbye(tmp_path):
    sent = []

    async def send(m):
        sent.append(m)

    session = CallSession(book=DemoBook(BOOK, None), model=ScriptedModel([]), send=send,
                          today_fn=lambda tz: TODAY,
                          settings=SessionSettings(silence_s=0.05, tail_s=0.0, words_per_s=10000))
    await setup(session)
    await asyncio.sleep(0.4)
    texts = [m.get("token") for m in sent if m["type"] == "text"]
    assert texts[0] == "Are you still there?"
    assert "Goodbye" in texts[1]
    assert sent[-1]["type"] == "end"


def test_caller_numbers_are_masked():
    assert mask_number("+12025550142") == "*** *** **42"
    assert mask_number(None) == "hidden"


@pytest.mark.asyncio
async def test_a_control_line_cut_off_by_the_token_cap_is_never_spoken(tmp_path):
    # Seen on 4 Dec 2026 with a thinking model: its reasoning used the token cap and the reply stopped
    # inside the control line. The caller hears a fixed line, and nothing is written to the record.
    session, sent, book, _ = make(['ACTION {"outcome": "confirmed", "date": "20'], tmp_path)
    await setup(session)
    await session.handle({"type": "prompt", "voicePrompt": "Yes, five hundred on Friday.", "last": True})
    await settle(session)
    assert "ACTION" not in spoken(sent) and "{" not in spoken(sent)
    assert spoken(sent) == "Sorry, I missed that. Could you say it again?"
    assert book.snapshot()["invoices"][0].get("collection") in (None, {})


@pytest.mark.asyncio
async def test_a_second_control_line_later_in_the_reply_is_not_spoken(tmp_path):
    session, sent, _, _ = make([
        'ACTION {"outcome": "none"}\nOf course, Sipho.\nACTION {"outcome": "none"}\nIs there anything else?',
    ], tmp_path)
    await setup(session)
    await session.handle({"type": "prompt", "voicePrompt": "Can you repeat that?", "last": True})
    await settle(session)
    assert "ACTION" not in spoken(sent)
    assert spoken(sent).split() == ["Of", "course,", "Sipho.", "Is", "there", "anything", "else?"]
    assert session.history[-1]["content"] == spoken(sent)


@pytest.mark.asyncio
async def test_the_model_client_sends_the_token_cap_and_keeps_the_finish_reason():
    import json as _json

    import httpx

    from imali_voice.llm import OpenAICompatible

    seen = {}

    def answer(request: httpx.Request) -> httpx.Response:
        seen.update(_json.loads(request.content))
        body = ('data: {"choices": [{"delta": {"content": "Thank you"}}]}\n\n'
                'data: {"choices": [{"delta": {}, "finish_reason": "length"}]}\n\n'
                "data: [DONE]\n\n")
        return httpx.Response(200, headers={"x-njere-provider": "vertex"}, content=body.encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    model = OpenAICompatible("https://gateway.test/v1", "k", "fast", max_tokens=1024, client=client,
                             extra_body={"reasoning_effort": "low"})
    pieces = [p async for p in model.stream([{"role": "user", "content": "hi"}])]
    assert pieces == ["Thank you"]
    assert seen["max_tokens"] == 1024 and seen["reasoning_effort"] == "low" and seen["stream"] is True
    assert model.last_finish == "length" and model.last_provider == "vertex"
    await client.aclose()

import json
import time
from pathlib import Path
from xml.etree import ElementTree

from starlette.testclient import TestClient
from twilio.request_validator import RequestValidator

from imali_voice.app import DailyLimits, create_app
from imali_voice.config import Settings
from imali_voice.llm import ScriptedModel
from imali_voice.records import DemoBook
from imali_voice.session import SessionSettings

BOOK = Path(__file__).resolve().parent.parent / "data" / "demo_book.json"
TOKEN = "test-auth-token-not-a-real-one"
PUBLIC = "https://voice.example.test"


def app_with(replies, tmp_path, **settings_kw):
    settings = Settings(public_url=PUBLIC, twilio_auth_token=TOKEN, **settings_kw)
    return create_app(settings, book=DemoBook(BOOK, tmp_path / "state.json"), model=ScriptedModel(replies),
                      session_settings=SessionSettings(silence_s=60, tail_s=0.0, words_per_s=1000))


def sign(url, params):
    return RequestValidator(TOKEN).compute_signature(url, params)


def call_form(sid="CA00000000000000000000000000000001", number="+12025550100"):
    return {"CallSid": sid, "From": number, "To": "+12025550199", "Direction": "inbound"}


def test_twiml_refuses_an_unsigned_request(tmp_path):
    client = TestClient(app_with([], tmp_path))
    r = client.post("/twiml", data=call_form())
    assert r.status_code == 403
    r = client.post("/twiml", data=call_form(), headers={"X-Twilio-Signature": "forged"})
    assert r.status_code == 403


def test_twiml_answers_with_conversation_relay_and_the_balance(tmp_path):
    client = TestClient(app_with([], tmp_path))
    form = call_form()
    r = client.post("/twiml", data=form, headers={"X-Twilio-Signature": sign(PUBLIC + "/twiml", form)})
    assert r.status_code == 200
    relay = ElementTree.fromstring(r.text).find("./Connect/ConversationRelay")
    assert relay.get("url") == "wss://voice.example.test/relay"
    assert "one thousand two hundred and forty rand" in relay.get("welcomeGreeting")
    assert relay.get("interruptible") == "any" and relay.get("ignoreBackchannel") == "true"
    assert relay.get("turnDetection") == "true"
    assert relay.find("Parameter").get("value") == "inv-sipho-0042"


def test_the_line_is_capped_per_number_per_day(tmp_path):
    client = TestClient(app_with([], tmp_path, calls_per_number_per_day=2, max_calls=50))
    answers = []
    for i in range(3):
        form = call_form(sid=f"CA{i:032d}")
        answers.append(client.post("/twiml", data=form,
                                   headers={"X-Twilio-Signature": sign(PUBLIC + "/twiml", form)}).text)
    assert "ConversationRelay" in answers[1]
    assert "call limit" in answers[2] and "ConversationRelay" not in answers[2]


def test_a_whole_call_over_the_socket_writes_the_record_and_hides_the_number(tmp_path):
    replies = ['ACTION {"outcome": "callback", "date": null, "note": "wants to talk to Thandi", "end": true}\n'
               "Of course. Thandi will call you back. Goodbye."]
    app = app_with(replies, tmp_path)
    client = TestClient(app)
    form = call_form()
    client.post("/twiml", data=form, headers={"X-Twilio-Signature": sign(PUBLIC + "/twiml", form)})
    with client.websocket_connect("/relay", headers={"X-Twilio-Signature":
                                                     sign("wss://voice.example.test/relay", {})}) as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": form["CallSid"], "from": form["From"],
                                 "customParameters": {"invoice_id": "inv-sipho-0042"}}))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "Can Thandi call me?", "last": True}))
        words, ended = "", None
        deadline = time.time() + 5
        while time.time() < deadline:
            msg = json.loads(ws.receive_text())
            if msg["type"] == "text":
                words += msg["token"]
            if msg["type"] == "end":
                ended = msg
                break
    assert words == "Of course. Thandi will call you back. Goodbye."
    assert ended is not None
    board = client.get("/board.json").json()
    assert board["book"]["invoices"][0]["collection_status"] == "asked for a call back"
    text = json.dumps(board)
    assert "5550100" not in text and "**00" in text


def test_the_socket_refuses_a_forged_signature(tmp_path):
    client = TestClient(app_with([], tmp_path))
    try:
        with client.websocket_connect("/relay", headers={"X-Twilio-Signature": "forged"}) as ws:
            ws.receive_text()
        raise AssertionError("the socket accepted a forged signature")
    except Exception as e:  # starlette raises WebSocketDisconnect with code 1008
        assert "1008" in repr(e) or "WebSocketDisconnect" in type(e).__name__


def test_the_line_has_a_daily_ceiling_for_every_caller_together(tmp_path):
    client = TestClient(app_with([], tmp_path, calls_per_day=2, max_calls=50))
    answers = []
    for i in range(3):
        form = call_form(sid=f"CA{i:032d}", number=f"+1202555010{i}")
        answers.append(client.post("/twiml", data=form,
                                   headers={"X-Twilio-Signature": sign(PUBLIC + "/twiml", form)}).text)
    assert "ConversationRelay" in answers[1]
    assert "all of today's calls" in answers[2] and "ConversationRelay" not in answers[2]


def test_the_daily_counts_survive_a_restart_and_keep_no_number(tmp_path):
    path = tmp_path / "limits.sqlite"
    first = DailyLimits(path, per_number=2, per_day=10)
    assert first.admit("+12025550100") is None
    assert first.admit("+12025550100") is None
    again = DailyLimits(path, per_number=2, per_day=10)   # a restart
    assert again.admit("+12025550100") == "number"
    assert again.admit("+12025550101") is None
    assert b"5550100" not in path.read_bytes()

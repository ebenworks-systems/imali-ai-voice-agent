# Imali AI voice agent: the collections call that listens

A shop owner should not have to phone every customer who owes money. The Imali AI voice agent makes that call for them: it states the balance from the shop's records, listens, agrees a day and an amount, lets the customer cut in or change their mind, and records the outcome against the invoice before the call ends.

It was built for the Twilio Voice AI Hackathon, Track 1 (The Voice AI Agent), on Twilio Conversation Relay. It comes from Imali AI, Africa's smartest AI Business OS: Imali AI runs the books, stock and sales of shops, suppliers and company groups. This repository is new work from 2 December 2026 and holds no Imali AI product code. This page is for the hackathon judges and for developers who want to run the agent themselves.

## What a call sounds like

You are Sipho Dube. You bought maize meal, cooking oil and sugar at Thandi's Corner Shop on credit, and invoice 42 for R1,240 was due on 14 November. The agent opens the moment the call connects:

> **Agent:** Hi Sipho, this is Imali AI calling for Thandi's Corner Shop. I'm calling about invoice forty-two for one thousand two hundred and forty rand. It was due on Saturday the fourteenth of November. Are you able to pay it this week?

> **Sipho:** Hi. Can you tell me exactly what's on the invoice?
>
> **Agent:** It is four bags of ten kilogram maize meal, four bottles of two litre cooking oil, and four bags of five kilogram sugar. Would you like to pay this week?
>
> **Sipho** (cutting in): Sorry, sorry. I already paid five hundred rand last week, in cash.
>
> **Agent:** Our records do not show that payment, so Thandi will check the cash records and follow up with you. Is there anything else?
>
> **Sipho:** No, that's it.
>
> **Agent:** Thank you, Sipho. Have a wonderful day. Goodbye.

The agent hangs up, and invoice 42 now reads "disputed", with the note "paid five hundred rand in cash last week" waiting for Thandi. Those lines are word for word from a test run on 4 December 2026.

Things worth trying on a call: ask what the invoice was for; talk over the agent while it answers; say "yes" and then add the day a moment later; offer part now and the rest at month end; say it is the wrong number; or go quiet.

## How it works

```mermaid
flowchart LR
    caller(["Caller's phone"]) -- "dials the shop's number" --> voice["Twilio Voice"]
    voice -- "POST /twiml (signed)" --> twiml["/twiml<br/>builds the greeting<br/>from the record"]
    twiml -- "Connect + ConversationRelay<br/>welcomeGreeting = the balance" --> voice
    voice <--> relay["Twilio Conversation Relay<br/>speech to text, text to speech,<br/>turn detection, barge-in<br/>(the caller talking over the agent)"]
    relay <-- "WebSocket /relay (signed)<br/>prompt, interrupt, keypad tones in<br/>text tokens, end out" --> session["CallSession<br/>one per call"]
    session -- "streamed chat request" --> model["Any chat model with<br/>an OpenAI-style API"]
    session -- "checked outcome" --> book[("The book<br/>the shop's own file, or invoices<br/>read from a live Imali AI business")]
    book --> board["/board<br/>the record and the call, live"]
    session --> board
```

- **The facts come from the record, not the model.** Code builds the opening line from the invoice, and Twilio speaks it as the `welcomeGreeting` (the first words of the call, set in the TwiML, the instructions Twilio reads when a call comes in) the instant the call connects: no model wait before the caller hears the amount, and the amount always matches the record.
- **Every reply is checked before it is spoken.** The model starts each reply with one control line, `ACTION {...}`, saying whether the caller just agreed something. The service checks it against the record (a real day between today and sixty days ahead, an amount no larger than what is owed), writes a valid outcome, and then lets the words through. A promise that fails the check is never written; the caller hears "Which day will you be able to pay it?" instead.
- **Interruptions land where the caller heard them.** When the caller talks over the agent, Conversation Relay stops speaking and sends `utteranceUntilInterrupt`, the words the caller actually heard. The service cancels the reply in flight and cuts the agent's last message to exactly those words, so the model answers what the caller said instead of finishing its sentence. Words a caller adds before hearing any reply are folded into one turn.
- **Built for a phone line that strangers can call.** It answers calls and has no code that dials a number. Every Twilio request and the WebSocket are checked against `X-Twilio-Signature`. The line takes two calls at once, a set number per caller per day and a daily ceiling overall, and the counts carry over a restart. Caller numbers are shown masked.

The full design is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Why Conversation Relay

The rules allow Conversation Relay, Agent Connect, Media Streams and Elastic SIP Trunking. Judging asks for real-time speech, natural interruptions and low latency. Conversation Relay keeps speech recognition, speech synthesis, the decision that the caller has finished speaking, and the caller's ability to talk over the agent inside Twilio, next to the call, and hands this service text plus the exact words a caller heard before cutting in. That is what makes interruption handling precise, and it leaves one model call as the whole of this service's work per turn. Media Streams would carry raw audio to this service, which would then have to turn speech into text, text back into speech and judge when the caller has stopped, on every turn; Agent Connect hands the conversation to Twilio's own agent layer, away from the record checks above.

## Measured

On 4 December 2026 the simulator played six callers three times each against the service and a real model, 18 calls in all: a customer who first asks what the invoice was for, one who cuts in with a cash payment the shop has no record of, one who has lost their job, one who says yes and adds the day a moment later, a wrong number, and one who offers part on Friday and the rest at month end. All 18 calls ended with the expected record: the right outcome every time, and for each promise the right day and amount.

Run the same check yourself with `.venv/bin/python -m imali_voice.simulator --url <your service> all`; the callers are in `data/scenarios.json`.

## Run it

You need Python 3.11 or newer.

```sh
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q tests
```

### On your computer

The simulator plays Twilio's side of Conversation Relay (TwiML, the WebSocket `setup`, final prompts and interrupts) against the real service, with a scripted stand-in for the model:

```sh
.venv/bin/python -m imali_voice.simulator --offline all
```

### With a real model

Any chat model with an OpenAI-style API works. Copy `.env.example` to `.env`, set `LLM_BASE_URL` (ending in `/v1`), `LLM_API_KEY` and `LLM_MODEL`, then:

```sh
ALLOW_UNSIGNED=1 PUBLIC_URL=http://127.0.0.1:8080 .venv/bin/python -m imali_voice.app
# in a second terminal
.venv/bin/python -m imali_voice.simulator --url http://127.0.0.1:8080 all
.venv/bin/python -m imali_voice.simulator --url http://127.0.0.1:8080 --interactive   # you type the caller's lines
```

Open `http://127.0.0.1:8080/board` to watch the record change during a call.

### On a Twilio number

1. Run the service where Twilio can reach it over HTTPS, with `PUBLIC_URL` set to that address, `TWILIO_AUTH_TOKEN` set and `ALLOW_UNSIGNED` unset.
2. In the Twilio console, set the number's voice webhook ("A call comes in") to `POST https://<your address>/twiml`.
3. Call the number.

`/twiml?invoice=<id>` picks another invoice from the book; `BOOK=imali` with `IMALI_API_KEY` reads invoices from a live Imali AI business instead of the shop in `data/`, and keeps each call's outcome in the service's own state file.

## What is in here

| Path | What it is |
| --- | --- |
| `imali_voice/app.py` | The web service: `/twiml`, the `/relay` WebSocket, `/board`, signature checks and limits |
| `imali_voice/session.py` | One call: turns, streaming, interruptions, silence, the end of the call |
| `imali_voice/script.py` | The opening line, the model's instructions and the control-line check |
| `imali_voice/speech.py` | Amounts, dates and invoice numbers in spoken words |
| `imali_voice/records.py` | The shop's book and the Imali AI merchant API reader |
| `imali_voice/simulator.py` | The local Conversation Relay simulator and its timing |
| `data/` | Thandi's Corner Shop's book and the simulator's callers |
| `tests/` | The tests |

## New work for the hackathon

Every file here was written for this entry, from 2 December 2026; the commit history carries the dates. [docs/NEW-WORK.md](docs/NEW-WORK.md) lists each step.

## Licence

Apache-2.0. See [LICENSE](LICENSE).

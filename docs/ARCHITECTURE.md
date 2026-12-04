# How the Imali AI voice agent works

## The parts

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

Twilio owns the audio. Conversation Relay turns the caller's speech into text, decides when they have finished a turn, speaks our text as it arrives and stops speaking the moment the caller talks over it. This service owns the words and the record. It never touches audio, so a turn costs one model call and nothing more.

## One call, step by step

1. The caller dials the shop's number. Twilio posts to `/twiml`. The service checks `X-Twilio-Signature` and the line's limits (two calls at once, a per-number and a whole-line daily ceiling kept in SQLite), then reads the invoice from the book.
2. Code builds the opening line from the record: who is calling, the invoice, the balance, the due date and one question. It goes back as the `welcomeGreeting` of `<ConversationRelay>`, so Twilio speaks it the instant the call connects. No model runs before the caller hears the amount, and the amount always matches the record.
3. Conversation Relay opens the WebSocket to `/relay` (signed again) and sends `setup`. A `CallSession` starts with the greeting as the first message of the conversation.
4. Each time the caller finishes a sentence, Twilio sends a `prompt`. The session asks the model for a reply and streams it back token by token, so Twilio starts speaking on the first words.
5. Every model reply begins with one control line, `ACTION {...}`, that says whether the caller just agreed something: a promise to pay (day and amount), a decline, a dispute, a call back or a wrong person. The session reads and checks that line before a single word goes to Twilio. A promise must name a day between today and sixty days ahead and an amount no larger than what is owed. A line that fails the check is never written, and the caller hears a fixed question instead ("Which day will you be able to pay it?"). A valid outcome is written to the record first, then the words follow.
6. When the agent says goodbye, the session sends `end` with the outcome as `handoffData`, and Twilio hangs up after the last word is spoken.

The model gets the shop's facts and a dated list of the next two weeks, so "Friday" or "month end" becomes a real date in the record.

## Talking over the agent

Conversation Relay is started with `interruptible="any"`, `welcomeGreetingInterruptible="any"` and `ignoreBackchannel="true"`, so "mm-hm" leaves the agent speaking and a real sentence stops it.

- When the caller cuts in, Twilio stops speaking and sends `interrupt` with `utteranceUntilInterrupt`, the exact words the caller heard. The session cancels the reply that is still streaming and cuts the agent's last message in the conversation to those words, ending in a dash. The model is told that a dash means it was cut off there, so it answers what the caller said instead of finishing its sentence.
- When the caller adds words before hearing any reply ("Yes, I can pay it." then "On Friday, all of it."), the session cancels the reply it had started and answers both sentences as one turn.
- When the caller goes quiet, the agent asks once whether they are still there, then says goodbye. Every call ends by five minutes.

## The record

The book is an interface with two implementations:

- `DemoBook` reads `data/demo_book.json`, Thandi's Corner Shop and its customers, and writes each call's outcome to a state file. The book is reset for each call, so every caller starts from the same invoices.
- `ImaliBook` reads invoices from a live Imali AI business through its merchant API (`GET /api/v1/merchant/invoices`, a key with `invoices:read`) and keeps the call outcome in this service's state file.

The board at `/board` reads `/board.json`: the invoices with their collection status, the live call's turns and the last ten calls. A caller's number is masked everywhere (`*** *** **42`), and the daily limits count numbers by a salted hash, so no full number is kept.

## Safety

- The service answers calls. It has no code that dials a number.
- Every request from Twilio, the TwiML webhook and the WebSocket alike, is checked against `X-Twilio-Signature`.
- Two calls at once, a per-number daily limit and a daily ceiling for the whole line, kept in SQLite so a restart resets nothing.
- The model is told to state facts from the record it was given and nothing else, to stay calm and courteous with no talk of penalties or legal action, and to hand any question the record cannot answer to the shop owner.

## Measuring speed without a phone line

`python -m imali_voice.simulator` plays Twilio's side of Conversation Relay against a running service. It fetches the TwiML, opens the WebSocket, sends `setup`, then each caller line as a final `prompt`, and an `interrupt` partway through a reply where a scenario asks for one. It times each turn from the caller's final prompt to the first text token back. That is this service's share of the delay, the model included. Twilio's speech recognition before the prompt and its speech synthesis after the token add to it on a real call, and a real call measures them.

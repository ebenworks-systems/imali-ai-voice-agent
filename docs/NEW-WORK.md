# New work for the Twilio Voice AI Hackathon

Imali AI, the business OS this agent comes from, existed before the hackathon. Everything in this repository was written for the entry, starting on 2 December 2026. No Imali AI product code is in it: the agent reads Imali AI's records through the product's public merchant API, or uses Thandi's Corner Shop in `data/`.

Each step below is a commit; `git log --date=iso` shows the same dates.

| Date | Commit | What was added |
| --- | --- | --- |
| 2 Dec 2026 | `dd9778c` | The project starts: settings, Thandi's Corner Shop's book and the record format. |
| 2 Dec 2026 | `0300b15` | The Conversation Relay service (`/twiml` with the greeting built from the record, the signed `/relay` WebSocket), the call script with the checked `ACTION` control line, interruption handling (reply cancelled, history cut to the words heard), added words folded into one turn, silence checks and the five-minute cap, the record write-back, the Imali AI merchant API reader, a first live board, the local Conversation Relay simulator and 20 tests. |
| 4 Dec 2026 | `6686bfb` | A dated two-week calendar in the model's instructions, so "Friday" becomes the right day in the record; agreements said back before goodbye; daily call limits per caller and for the whole line kept in SQLite; each turn records which model provider answered; the simulator gives every call its own number from the range kept for tests, drops words queued before an interrupt and checks the promised day and amount; the Apache-2.0 licence, `.env.example` and the architecture document. |
| 4 Dec 2026 | latest commit (see `git log`) | The README and this list; a token cap that leaves room for a thinking model's reasoning, and the reason each reply stopped kept with the turn; a filter that keeps any cut-off or repeated control line out of speech; the simulator reports an interruption as the words heard so far, as Twilio does. |

import pytest
from datetime import date, timedelta
from pathlib import Path

from imali_voice.records import DemoBook
from imali_voice.script import (CLARIFY_DATE, CLARIFY_FAR, Action, check_action, opening_line, parse_action,
                                system_prompt)
from imali_voice.speech import date_words, invoice_words, money_words, number_words, ordinal_words

BOOK = Path(__file__).resolve().parent.parent / "data" / "demo_book.json"
TODAY = date(2026, 12, 2)  # a Wednesday


def test_numbers_and_money_are_words():
    assert number_words(1240) == "one thousand two hundred and forty"
    assert number_words(1005) == "one thousand and five"
    assert number_words(21) == "twenty-one"
    assert money_words(124000, "ZAR") == "one thousand two hundred and forty rand"
    assert money_words(38050, "ZAR") == "three hundred and eighty rand and fifty cents"
    assert money_words(100, "USD") == "one dollar"
    assert money_words(201, "USD") == "two dollars and one cent"
    assert money_words(5, "ZAR") == "five cents"


def test_dates_and_invoices_are_words():
    assert ordinal_words(14) == "fourteenth"
    assert ordinal_words(23) == "twenty-third"
    assert ordinal_words(30) == "thirtieth"
    assert ordinal_words(1) == "first"
    assert date_words(date(2026, 11, 14)) == "Saturday the fourteenth of November"
    assert date_words(TODAY, TODAY) == "today"
    assert date_words(TODAY + timedelta(days=1), TODAY) == "tomorrow"
    assert date_words(date(2027, 1, 8), TODAY) == "Friday the eighth of January twenty twenty-seven"
    assert invoice_words("INV-0042") == "invoice forty-two"


def test_opening_line_states_the_balance_from_the_record():
    book = DemoBook(BOOK, None)
    line = opening_line(book.invoices["inv-sipho-0042"], book.business, TODAY)
    assert line.startswith("Hi Sipho, this is Imali AI calling for Thandi's Corner Shop.")
    assert "invoice forty-two for one thousand two hundred and forty rand" in line
    assert "Saturday the fourteenth of November" in line
    assert not any(ch.isdigit() for ch in line)


def test_opening_line_counts_a_part_payment():
    book = DemoBook(BOOK, None)
    line = opening_line(book.invoices["inv-grace-0038"], book.business, TODAY)
    assert "one thousand rand you've paid" in line
    assert "one thousand five hundred rand is still open" in line


def test_system_prompt_holds_only_record_facts_and_the_control_line():
    book = DemoBook(BOOK, None)
    prompt = system_prompt(book.invoices["inv-sipho-0042"], book.business, TODAY, None)
    assert "Still owed: one thousand two hundred and forty rand (124000 cents)" in prompt
    assert 'ACTION {"outcome": "none"}' in prompt
    assert "eighteen days ago" in prompt


def test_parse_action_reads_the_control_line_or_says_it_is_speech():
    a = parse_action('ACTION {"outcome": "confirmed", "date": "2026-12-04", "amount_cents": 124000}')
    assert a == Action(outcome="confirmed", on=date(2026, 12, 4), amount_cents=124000)
    assert parse_action('`ACTION: {"outcome": "none", "end": true}`').end is True
    assert parse_action("Thank you, I've noted that.") is None
    assert parse_action("ACTION {not json}").readable is False


def test_check_action_writes_only_what_the_record_allows():
    book = DemoBook(BOOK, None)
    inv = book.invoices["inv-sipho-0042"]
    ok = check_action(Action("confirmed", on=TODAY + timedelta(days=2), amount_cents=999999), inv, TODAY, "CA1")
    assert ok.outcome is not None and ok.outcome.amount_cents == inv.balance_cents  # capped at what is owed
    assert check_action(Action("confirmed"), inv, TODAY, "CA1").clarify == CLARIFY_DATE
    assert check_action(Action("confirmed", on=TODAY - timedelta(days=1)), inv, TODAY, "CA1").clarify == CLARIFY_DATE
    assert check_action(Action("confirmed", on=TODAY + timedelta(days=90)), inv, TODAY, "CA1").clarify == CLARIFY_FAR
    assert check_action(Action("pay_with_crypto"), inv, TODAY, "CA1").outcome is None
    assert check_action(Action(readable=False, end=True), inv, TODAY, "CA1").end is False
    declined = check_action(Action("declined", note="lost job", end=True), inv, TODAY, "CA1")
    assert declined.outcome.kind == "declined" and declined.end


def _filtered(text: str, step: int) -> str:
    from imali_voice.script import SpeechFilter
    f = SpeechFilter()
    out = "".join(f.feed(text[i:i + step]) for i in range(0, len(text), step))
    return out + f.flush()


@pytest.mark.parametrize("step", [1, 3, 7, 1000])
def test_the_speech_filter_drops_control_lines_however_the_text_is_split(step):
    assert _filtered('Thank you.\nACTION {"outcome": "none"}\nGoodbye.', step) == "Thank you.\nGoodbye."
    assert _filtered('Thank you.\nACTION {"outcome": "confirmed", "date": "20', step) == "Thank you.\n"
    assert _filtered("Thank you.\nACT", step) == "Thank you.\n"
    assert _filtered("Actions are noted. ACTION words mid-line stay.", step) == "Actions are noted. ACTION words mid-line stay."
    assert _filtered("ACTIONS and A day", step) == "ACTIONS and A day"


def test_a_cut_off_control_line_is_unreadable_not_speech():
    from imali_voice.script import parse_action
    action = parse_action('ACTION {"outcome": "confirmed", "date":')
    assert action is not None and action.readable is False
    assert parse_action("Action is needed on this invoice.") is None

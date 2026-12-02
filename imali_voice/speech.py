"""Amounts, dates and invoice numbers written the way a person says them.

Text-to-speech reads "R1,240.00" or "2026-11-14" badly, and Twilio's own guidance is to send numbers and
dates as words. Every figure the agent speaks passes through here, so the call never depends on how a
speech engine guesses at symbols.
"""
from __future__ import annotations

from datetime import date

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
         "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_ORDINAL_ONES = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth",
                 "nine": "ninth", "twelve": "twelfth"}
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"]
_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

# Major unit, minor unit, and whether the major name takes an "s" in the plural.
_CURRENCIES: dict[str, tuple[str, str, bool]] = {
    "ZAR": ("rand", "cent", False),
    "USD": ("dollar", "cent", True),
    "KES": ("shilling", "cent", True),
    "BWP": ("pula", "thebe", False),
    "NGN": ("naira", "kobo", False),
    "GBP": ("pound", "penny", True),
    "EUR": ("euro", "cent", True),
}


def number_words(n: int) -> str:
    """Whole numbers below one billion in British English: 1240 -> 'one thousand two hundred and forty'."""
    if n < 0:
        return "minus " + number_words(-n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        return _TENS[tens] + ("" if ones == 0 else "-" + _ONES[ones])
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        return _ONES[hundreds] + " hundred" + ("" if rest == 0 else " and " + number_words(rest))
    if n >= 1_000_000_000:
        raise ValueError(f"number too large to say: {n}")
    for size, name in ((1_000_000, "million"), (1000, "thousand")):
        if n >= size:
            big, rest = divmod(n, size)
            head = number_words(big) + " " + name
            if rest == 0:
                return head
            return head + (" and " if rest < 100 else " ") + number_words(rest)
    raise AssertionError("unreachable")


def ordinal_words(n: int) -> str:
    """1 -> 'first', 14 -> 'fourteenth', 23 -> 'twenty-third', 30 -> 'thirtieth'."""
    words = number_words(n)
    cut = max(words.rfind("-"), words.rfind(" "))
    head, last = words[:cut + 1], words[cut + 1:]
    if last in _ORDINAL_ONES:
        last = _ORDINAL_ONES[last]
    elif last.endswith("y"):
        last = last[:-1] + "ieth"
    else:
        last = last + "th"
    return head + last


def money_words(cents: int, currency: str) -> str:
    """124000, 'ZAR' -> 'one thousand two hundred and forty rand'; 38050 -> '... rand and fifty cents'."""
    major_name, minor_name, plural_s = _CURRENCIES.get(currency.upper(), (currency.upper(), "cent", False))
    major, minor = divmod(abs(int(cents)), 100)
    major_text = number_words(major) + " " + major_name + ("s" if plural_s and major != 1 else "")
    if minor == 0:
        return major_text
    minor_text = minor_name if minor == 1 else {"penny": "pence"}.get(minor_name, minor_name + "s")
    if major == 0:
        return number_words(minor) + " " + minor_text
    return f"{major_text} and {number_words(minor)} {minor_text}"


def year_words(year: int) -> str:
    """2027 -> 'twenty twenty-seven'."""
    if 2010 <= year <= 2099:
        return "twenty " + number_words(year - 2000)
    return number_words(year)


def date_words(d: date, today: date | None = None) -> str:
    """'Friday the fourteenth of November'; 'today' and 'tomorrow' when they apply."""
    if today is not None:
        if d == today:
            return "today"
        if (d - today).days == 1:
            return "tomorrow"
    text = f"{_WEEKDAYS[d.weekday()]} the {ordinal_words(d.day)} of {_MONTHS[d.month - 1]}"
    if today is not None and d.year != today.year:
        text += " " + year_words(d.year)
    return text


def invoice_words(invoice_number: str) -> str:
    """'INV-0042' -> 'invoice forty-two'. Prefixes and leading zeros are not spoken."""
    digits = "".join(ch for ch in invoice_number if ch.isdigit())
    if not digits:
        return "invoice " + invoice_number
    return "invoice " + number_words(int(digits))


def duration_words(days: int) -> str:
    """18 -> 'eighteen days', 21 -> 'three weeks', 1 -> 'one day'."""
    if days == 1:
        return "one day"
    if days >= 14 and days % 7 == 0:
        return number_words(days // 7) + " weeks"
    return number_words(days) + " days"

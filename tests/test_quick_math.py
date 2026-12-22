"""Sums, conversions and counting are worked out, never guessed: "What's 23*17?" was answered "406" three times in a row
(training, 2026-12-20). Only whole messages count as a sum: phone numbers, dates and stories with numbers do not."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_security_gates.py

from __future__ import annotations

import asyncio

import pytest

from app.services import exact
from app.skills import tools as registry
from app.skills.tools import ToolContext
from tests.conftest import drain_jobs
from tests.test_planner_flow import assistants, new_chat, plan, send, step
from tests.test_security_gates import llm  # noqa: F401


# ------------------------------------------------------------------------------------------------- the results
@pytest.mark.parametrize(
    "sum_,said",
    [
        ("What's 23*17?", "23 × 17 = 391"),
        ("17 times 23", "17 × 23 = 391"),
        ("15% of 240", "15% of 240 = 36"),
        ("Work out 15 percent of 240.", "15% of 240 = 36"),
        ("240 + 19%", "240 + 19% = 285.6"),
        ("40 - 25%", "40 − 25% = 30"),
        ("(3+4)*5/2", "(3 + 4) × 5 ÷ 2 = 17.5"),
        ("2 + 2 * 3", "2 + 2 × 3 = 8"),
        ("0.1 + 0.2", "0.1 + 0.2 = 0.3"),
        ("the square root of 144", "The square root of 144 = 12"),
        ("sqrt(2)", "Sqrt(2) ≈ 1.4142"),
        ("5!", "5! = 120"),
        ("2^10", "2^10 = 1,024"),
        ("2/3", "2 ÷ 3 ≈ 0.6667"),
        ("half of 91", "Half of 91 = 45.5"),
        ("-5 + 3", "-5 + 3 = -2"),
        ("1,234,567 * 3", "1,234,567 × 3 = 3,703,701"),
        ("17 mod 5", "17 mod 5 = 2"),
        ("round 3.14159 to two decimal places", "3.14159 rounded is 3.14"),
        ("round 1250 to the nearest hundred", "1250 rounded is 1,300"),
    ],
)
def test_sums(sum_, said):
    assert exact.calculate(sum_)["message"] == said


@pytest.mark.parametrize(
    "text",
    [
        "",
        "what is love",
        "1/0",
        "2**99999",
        "9**9**9",
        "__import__('os').system('x')",
        "41!",
        "sqrt(0 - 4)",
        "x" * 400,
        "1 +",
        "open('a')",
        "0xff.real",
        "'a' * 3",
    ],
)
def test_what_is_no_sum_is_refused_with_a_reason(text):
    with pytest.raises(exact.NotExact) as no:
        exact.calculate(text)
    assert str(no.value)


@pytest.mark.parametrize(
    "args,said",
    [
        ((5, "miles", "km"), "5 mi ≈ 8.0467 km"),
        ((100, "F", "C"), "100 °F ≈ 37.78 °C"),
        ((37, "celsius", "f"), "37 °C = 98.6 °F"),
        (("1,5000", "m", "km"), "15,000 m = 15 km"),
        ((3, "cups", "ml"), "3 cups ≈ 709.7647 ml"),
        ((2, "GB", "MB"), "2 GB = 2,000 MB"),
        ((6, "feet", "cm"), "6 ft = 182.88 cm"),
        ((90, "minutes", "hours"), "90 min = 1.5 h"),
        ((1, "acre", "m2"), "1 acre ≈ 4,046.8564 m²"),
    ],
)
def test_conversions(args, said):
    assert exact.convert(*args)["message"] == said


def test_units_that_do_not_fit_or_do_not_exist():
    with pytest.raises(exact.NotExact, match="cannot be converted"):
        exact.convert(5, "ft", "kg")
    with pytest.raises(exact.NotExact, match="don't know the unit"):
        exact.convert(5, "foos", "m")


@pytest.mark.parametrize(
    "text,what,said",
    [
        ("strawberry", "r", "The letter “r” appears 3 times in “strawberry”."),
        ("banana", "z", "The letter “z” is not in “banana”."),
        ("to be or not to be", "be", "“be” appears twice in “to be or not to be”."),
        ("Maybe", "be", "“be” is not in “Maybe”."),
        ("The quick brown fox", "", "“The quick brown fox” has 4 words, 16 letters and 19 characters with spaces."),
    ],
)
def test_counting(text, what, said):
    assert exact.count(text, what)["message"] == said


# ------------------------------------------------------------------------------------------------- which messages
def _steps(text: str) -> list[tuple[str, str]]:
    from app.services import planner
    from app.skills import routing

    intent = planner.detect_intents(text)
    if not intent.actionable or not routing.direct(intent.intents, text):
        return []
    found = planner.rule_based_steps(intent, text, [], [])
    return [
        (s.tool, asyncio.run(registry.call(s.tool, ToolContext(), s.args)).get("message", ""))
        for s in found
        if s.tool.startswith("math.")
    ]


# ------------------------------------------------------------------------------------- whole numbers and weekdays
@pytest.mark.parametrize(("question", "said"), [
    ("Is 97 a prime number?", "Yes, 97 is a prime number: only 1 and 97 divide it."),  # "No, 97 is a prime number."
    ("is 91 prime?", "No, 91 is not a prime number: 91 = 7 × 13."),
    ("is 1 a prime number", "No, 1 is neither prime nor composite."),
    ("is 12 composite?", "Yes, 12 is a composite number: 12 = 2² × 3."),
    ("Is 1,000,003 a prime number?", "Yes, 1,000,003 is a prime number: only 1 and 1,000,003 divide it."),
    ("is 7 an even number?", "No, 7 is odd."),
    ("is 84 divisible by 7?", "Yes, 84 is divisible by 7: 84 ÷ 7 = 12."),
    ("is 85 a multiple of 7?", "No, 85 is not divisible by 7: 85 ÷ 7 = 12 with a remainder of 1."),
    ("is 144 a perfect square?", "Yes, 144 is a perfect square: 12 × 12."),
    ("What are the prime factors of 84?", "84 = 2² × 3 × 7"),
    ("factors of 36", "The factors of 36 are 1, 2, 3, 4, 6, 9, 12, 18 and 36."),
    ("gcd of 12 and 18", "The greatest common divisor of 12 and 18 is 6."),
    ("what is the least common multiple of 4, 6 and 10?", "The least common multiple of 4, 6 and 10 is 60."),
    ("list the prime numbers up to 20", "The prime numbers up to 20 are 2, 3, 5, 7, 11, 13, 17 and 19."),
    ("If today is Wednesday, what day will it be in 10 days?",
     "**Saturday**: 10 days after Wednesday (10 days are 1 week and 3 days)."),
    ("It's Monday. Which weekday is it 16 days from now?",
     "**Wednesday**: 16 days after Monday (16 days are 2 weeks and 2 days)."),
    ("It is Friday, what day was it 3 days ago?", "**Tuesday**: 3 days before Friday."),
    ("what day is three weeks from Tuesday?", "**Tuesday**: three weeks after Tuesday."),
    ("A shirt costs $40 and is 25% off. What's the final price?",  # "The final price is ₹2,000", three times
     "**$30**: 25% of $40 is $10, and that comes off the price."),
    ("The lamp is 80 euros with a 15% discount. How much does it cost now?",
     "**68 euros**: 15% of 80 euros is 12 euros, and that comes off the price."),
    ("what is 25% off $19.99?", "**$14.99**: 25% of $19.99 is $5, and that comes off the price."),
    ("what's an 18% tip on a $62.50 bill?", "The tip is **$11.25** (18% of $62.50), together $73.75."),
])
def test_whole_numbers_and_weekdays(question, said):
    assert exact.facts(question)["message"] == said
    found = planner_read(question)
    assert found == ("math.facts", True), found  # the skill's quick step alone, without a model


@pytest.mark.parametrize("text", [
    "is 97 a lucky number?", "is 12 a good age for a phone?", "It's Wednesday, remind me in 3 days to call mum",
    "write a python function that checks if 97 is prime", "what are the factors of success?", "what day is it today?",
    "the shirt is 25% off today, should I buy it?", "A shirt costs $40 and is 25% off. Is that a good deal?"])
def test_other_questions_about_numbers_and_days_are_left_alone(text):
    assert planner_read(text)[0] != "math.facts"
    with pytest.raises(exact.NotExact):
        exact.facts(text)


def test_a_number_too_large_to_take_apart_is_refused():
    with pytest.raises(exact.NotExact, match="too large"):
        exact.facts("is 1000000000000000000000007 a prime number?")


def planner_read(text: str) -> tuple[str, bool]:
    """(the tool of the first quick step, whether the quick steps alone plan it)"""
    from app.services import planner
    from app.skills import routing

    intent = planner.detect_intents(text)
    steps = planner.rule_based_steps(intent, text, [])
    return (steps[0].tool if steps else "", routing.direct(intent.intents, text))


@pytest.mark.parametrize(
    "text,said",
    [
        ("What's 23*17?", "23 × 17 = 391"),
        ("(3+4)*5/2", "(3 + 4) × 5 ÷ 2 = 17.5"),
        ("12*3=", "12 × 3 = 36"),
        ("What is 17% of 240?", "17% of 240 = 40.8"),
        ("Round 3.14159 to two decimal places.", "3.14159 rounded is 3.14"),
        ("How many km are 5 miles?", "5 mi ≈ 8.0467 km"),
        ("convert 100 F to C", "100 °F ≈ 37.78 °C"),
        (
            "How many times does the letter r appear in the word strawberry?",
            "The letter “r” appears 3 times in “strawberry”.",
        ),
        ("Count the r's in 'strawberry'.", "The letter “r” appears 3 times in “strawberry”."),
        (
            "How many words are in the sentence 'The quick brown fox'?",
            "“The quick brown fox” has 4 words, 16 letters and 19 characters with spaces.",
        ),
        ("Was ist 17 × 23?", "17 × 23 = 391"),
    ],
)
def test_whole_messages_that_are_a_sum_need_no_model(text, said):
    assert [m for _, m in _steps(text)] == [said]


@pytest.mark.parametrize(
    "text",
    [
        "555-1234",
        "2026-12-20",
        "10/12/2026",
        "24/7",
        "my flight takes 10-12 hours",
        "explain this code: x = 3 * 4",
        "add 3 * 4 to my notes",
        "buy 3 x milk",
        "How many days are in a leap year?",
        "how many cups of coffee are ok per day?",
        "What's 23*17 and save it as a note",
        "what is 5 pounds in euros",
        "how many people live in Oslo?",
        "Three friends share a bill of $80 with a 10% tip. What does each of them pay?",
        "create a document with the result of 17 * 23",
    ],
)
def test_messages_that_only_hold_numbers_are_left_to_the_planner(text):
    assert _steps(text) == []


# ------------------------------------------------------------------------------------------------- in the chat
def test_the_answer_comes_without_a_model(auth_client, llm, fake_llm):
    llm.plan = RuntimeError("no plan is needed")
    fake_llm.reply = "406."
    cid = new_chat(auth_client)
    send(auth_client, cid, "What's 23*17?")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert (
        a["content"].startswith("23 × 17 = 391")
        and "406" not in a["content"]
        and a["meta"]["tools"] == ["math.calculate"]
    )


def test_a_planned_sum_is_used_in_the_next_step(auth_client, llm, fake_llm):
    llm.plan = plan(
        step("s1", "math.calculate", {"expression": "23 * 17"}),
        step("s2", "notes.add", {"title": "Sum", "body": "{{steps.s1.message}}"}),
    )
    fake_llm.reply = "I worked it out and saved it as a note."
    cid = new_chat(auth_client)
    send(auth_client, cid, "What's 23*17 and save it as a note")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    assert a["meta"]["tools"] == ["math.calculate", "notes.add"] and "saved it as a note" in a["content"]
    notes = auth_client.get("/api/notes", params={"q": "Sum"}).json()["items"]
    assert any("23 × 17 = 391" in str(n) for n in notes)

"""Asks Jev (TypeSafe) typed yes/no questions. It only answers; the callers decide what an answer means."""
from __future__ import annotations

import json
import re
import urllib.request

API = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-1.16.0"  # pinned: an alias can change its answers without warning


def ask(state: dict, questions: dict[str, str], key: str) -> dict[str, float]:
    """How likely each yes is, from 0 to 1. Raises when there is no complete answer."""
    if not key:
        raise ValueError("TYPESAFE_API_KEY is not set in config.env")
    payload = {"model": MODEL, "state": state,
               "questions": {name: {"type": "noul", "instructions": text} for name, text in questions.items()}}
    request = urllib.request.Request(API, json.dumps(payload).encode(), {
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "stream-factory"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        answers = json.load(reply)["answers"]
    return {name: float(answers[name]["noul"]) for name in questions}


# Where one sentence ends and the next begins. A dot inside a file name or a version number has no space after it.
SENTENCE_END = re.compile(
    r"""(?<=[.!?])(?<!\be\.g\.)(?<!\bi\.e\.)(?<!\bvs\.)(?<!\bcf\.)(?<!\bapprox\.)(?<!\bincl\.)"""
    r"""(?<!\bMr\.)(?<!\bMrs\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bSt\.)(?<!\b[Nn]o\.(?=\s+\d))"""
    r"""\s+(?=[A-Z0-9"'`(*\[]|[\w-]+\.\w)""")

# "test" as the thing asked for, not as in "test server" or "test builds": what follows tells them apart.
A_TEST = r"(?:(?:a|an|the|its|new|unit|automated|matching|all|existing|each|every|some|more)\s+)*tests?\b"
DOES = (r"(?=\s+(?:(?:also|still|then|now|each)\s+)?(?:(?:cover|check|show|prove|fail|pass|exercise|verify|verifie|"
        r"confirm|assert|make|catch|should|must|will|is|are)(?:s|es)?|for|that|which|of|covering)\b)")
NAMED = rf"(?:{DOES}|(?=\s*(?:[.,;:!?)]|$)))"
TESTED = rf"(?:tested(?=\s*(?:[.,;:!?)]|$))|covered\s+(?:by|with)\s+{A_TEST}{NAMED})"
TEST_SENTENCE = re.compile(
    rf"^\W*(?:(?:and|also),?\s+)?(?:(?:(?:add|write|include|extend|update)\s+|there\s+(?:is|are)\s+)?{A_TEST}{NAMED}"
    rf"|(?:each|every|all|both|this|these|that|it)\b(?:\s+of\s+\w+)?\s+(?:is|are|has|have|gets?)\s+(?:also\s+)?"
    rf"(?:{A_TEST}{NAMED}|{TESTED}))", re.IGNORECASE)
# What a test is asked to do, as in "a test checks it".
CHECKS = (r"(?=\s+(?:(?:also|still|then|now|each)\s+)?"
          r"(?:(?:covers?|checks?|shows?|proves?|confirms?|asserts?|verify|verifies|makes? sure)|for)\b)")
# The start of the part that asks for a test on top of something else. A "with a test that fails" can also
# say which thing is meant, so without punctuation before it, only a bare request ending the sentence counts.
TEST_PART = re.compile(
    rf"(?<=[^\s,;])(?:"
    rf"(?:\s*[,;(—–]|\s+-(?=\s))\s*(?:"
    rf"with\s+{A_TEST}{NAMED}"
    rf"|(?:and|plus)\s+(?:{A_TEST}(?:{CHECKS}|(?=\s*(?:[.;)]|$)))|(?:has|have|gets)\s+{A_TEST}{NAMED})"
    rf"|(?:and\s+)?(?:(?:is|are)\s+)?{TESTED}"
    rf"|(?<=[;(—–] ){A_TEST}{CHECKS})"
    rf"|\s+(?:(?:(?:with|and\s+(?:has|have|gets))\s+{A_TEST}(?:\s+for\s+(?:that|it|this|them|both|each))?)"
    rf"|and\s+(?:(?:is|are)\s+)?{TESTED})(?=\s*[.!?]?$))", re.IGNORECASE)


def without_tests(sentence: str) -> str:
    """What a sentence asks of the code: nothing when it is about tests."""
    if TEST_SENTENCE.match(sentence):
        return ""
    while found := TEST_PART.search(sentence):
        rest = sentence[found.end():]
        cut = re.search(r"(?=[;)]|,\s+(?:and|but)\b|$)", rest).start()
        dropped, rest = rest[:cut], rest[cut:]
        # A comma or dash further on may be where the sentence picks up again, so then nothing is cut.
        # The comma in "the old, broken code" is not one of those.
        dropped = re.sub(r"\b(?:a|an|the)\s+\w+,(?=\s+\w+\s+\w+[.!?]?$)", "", dropped)
        if not found.group().lstrip().startswith("(") and re.search(r",|—|–|\s-\s", dropped):
            break
        if found.group().lstrip().startswith("("):
            rest = rest.removeprefix(")")
        end = sentence[-1] if not rest and sentence[-1] in ".!?" else ""
        sentence = sentence[:found.start()] + rest + end
    return sentence


def requirements(issue_text: str) -> dict[str, str]:
    """The sentences to ask about, each under the name a doubt about it gets.
    The whole text when the issue has no list, and nothing when the list is all about tests."""
    asked = re.split(r"(?mi)^\W*leave alone\b", issue_text)[0]
    points = [p.strip() for p in re.findall(r"(?m)^[-*] (?:\[.\] )?(.+)", asked)]
    if not points:
        return {issue_text.strip(): issue_text.strip()}
    found = {}
    for point in points:
        sentences = SENTENCE_END.split(point)
        # Tests are run, and the reviewer reads them. Jev only gets the code.
        for sentence in filter(None, map(without_tests, sentences)):
            # One of several may only make sense next to the others, as in "It also works there."
            found[sentence if len(sentences) == 1 else f'{sentence} (from: "{point}")'] = sentence
    return found


def unmet(issue_text: str, change: str, key: str) -> dict[str, float]:
    """Requirements the change probably doesn't meet, with how likely it is that it does.
    One question each: asked about the whole change at once, Jev also says no to correct code."""
    points = requirements(issue_text)
    if not points:
        return {}
    answers = ask({"request": issue_text, "change": change},
                  {str(i): f"After `change`, does the code meet this requirement: {p}" for i, p in enumerate(points.values())}, key)
    return {name: answers[str(i)] for i, name in enumerate(points) if not answers[str(i)] >= 0.5}

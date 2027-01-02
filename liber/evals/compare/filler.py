"""Long texts that look like a project's files, made from a seed (§12, ADR 0032).

Real chats are full of files that were read once and don't matter any more. That's what a compaction should get rid of,
so a test chat needs a lot of it. The files here are about a service that imports other people's files. What they say
makes sense line by line, but nobody needs to know it.

Two things are left out on purpose: whole numbers with three digits or more, and the names of people, products and
formats. Those are what checks ask for, so a file can't have a right answer in it by chance.
"""

from collections.abc import Callable, Iterator
from itertools import product
from pathlib import PurePosixPath
from random import Random

SUBJECTS = (
    "The importer",
    "The download step",
    "The parser",
    "The clean-up",
    "The monthly report",
    "A partner's file",
    "An empty file",
    "A broken line",
    "The test run",
    "The status page",
    "The first run of the day",
    "A file with a wrong header",
    "The summary mail",
    "The old version",
)
ACTIONS = (
    "waits until the file before it is done",
    "is checked twice before anything is written",
    "leaves a short note in the log",
    "never stops the other files",
    "keeps the order in which things arrived",
    "can be started by hand",
    "needs no network",
    "takes longer than one would think",
    "is skipped without a warning",
    "can be repeated without any harm",
    "shows up on the status page first",
    "is put aside for a person to look at",
    "follows the same rules as on the test machine",
    "starts again from the last good line",
)
CONDITIONS = (
    "after a restart",
    "while another import is running",
    "if a partner sends the same file twice",
    "when the connection is slow",
    "at the end of a month",
    "unless somebody has switched that off",
    "as long as the disk isn't full",
    "when the clocks change in spring",
    "if the header is missing",
    "on weekends",
    "during a release",
    "before anyone has looked at it",
)
TOPICS = ("Downloads", "Broken lines", "Partners", "The status page", "Restarts", "Tests", "Clean-up", "Reports")
ASPECTS = ("what happens", "what can go wrong", "who to ask", "open questions", "an example")

PLACES = ("north", "east", "south", "west", "harbour", "hill", "lake", "station", "valley", "bridge")
EVENTS = (
    *["INFO  {file}: {n} rows read, {few} skipped"] * 5,
    *["INFO  {file}: downloaded in {few}.{n} seconds"] * 4,
    *["INFO  {file}: moved to the archive"] * 3,
    *["WARN  {file}: line {n} has no date, skipped"] * 2,
    "WARN  {file}: came twice, the second one is ignored",
    "WARN  status page not updated, {few} files are waiting",
    "ERROR {file}: the connection was closed after {n} seconds, trying again",
)

PAGES = (
    "the price list",
    "the search page",
    "the shopping cart",
    "the login page",
    "the order history",
    "the start page",
    "the stock levels",
    "the delivery dates",
    "the invoices",
)
SEEN = (
    "waited for the disk",
    "were answered from memory",
    "were as fast as ever",
    "came in pairs",
    "arrived out of order",
    "had to be sorted first",
    "waited for another request",
    "went to the second machine",
    "were sent again by the browser",
    "asked for the same thing twice",
    "needed more than one step",
    "took the long way round",
)
WHEN = (
    "right at the start",
    "in the last minute",
    "while the machines were busy",
    "after a quiet spell",
    "as they do every morning",
    "without anyone noticing",
    "just like the day before",
    "when many users came at once",
    "and then it was quiet again",
    "for no reason that we can see",
)

VERBS = ("read", "check", "merge", "sort", "split", "count", "trim", "pair", "label")
NOUNS = ("lines", "headers", "rows", "dates", "units", "partners", "pages", "notes")
BODIES = (
    """\
    kept = []
    for one in {noun}:
        if one.strip():
            kept.append(one)
    return kept
""",
    """\
    if not {noun}:
        return None
    first, *rest = {noun}
    return first, sorted(rest)
""",
    """\
    seen = set()
    for one in {noun}:
        if one in seen:
            continue
        seen.add(one)
    return len(seen)
""",
    """\
    found = {{}}
    for number, one in enumerate({noun}):
        found.setdefault(one[:{n}], []).append(number)
    return found
""",
    """\
    try:
        return [one.split(";")[{few}] for one in {noun}]
    except IndexError:
        return []
""",
)


def fill(size: int, piece: Callable[[], str]) -> str:
    """Pieces, one after another, until the text has `size` characters."""
    text = ""
    while len(text) < size:
        text += piece()
    return text


def sentences(random: Random) -> Iterator[str]:
    """Each one says something else, or a file would contradict itself in every second line."""
    pairs = list(product(SUBJECTS, ACTIONS))
    random.shuffle(pairs)
    for subject, action in pairs:
        yield f"{subject} {action} {random.choice(CONDITIONS)}."


def document(random: Random, size: int) -> str:
    """A page of documentation, in Markdown."""
    headings = list(product(TOPICS, ASPECTS))
    random.shuffle(headings)
    says = sentences(random)

    def section() -> str:
        topic, aspect = headings.pop()
        return f"## {topic}: {aspect}\n\n{' '.join(next(says) for _ in range(random.randint(3, 5)))}\n\n"

    return fill(size, section)


def log(random: Random, size: int) -> str:
    """A morning of the service's log."""
    seconds = random.randrange(5 * 3600, 7 * 3600)

    def line() -> str:
        nonlocal seconds
        seconds += random.randrange(2, 90)
        clock = f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"
        file = f"{random.choice(PLACES)}-{random.randrange(10, 99)}"
        few, n = random.randrange(1, 9), random.randrange(10, 99)
        return f"{clock} {random.choice(EVENTS).format(file=file, few=few, n=n)}\n"

    return fill(size, line)


def observations(random: Random, size: int) -> str:
    """What somebody saw while a web service was under load, line by line."""

    def line() -> str:
        what = f"{random.choice(PAGES)} {random.choice(SEEN)} {random.choice(WHEN)}"
        return f"- {random.randrange(10, 99)} requests for {what}.\n"

    return fill(size, line)


def module(random: Random, size: int) -> str:
    """A Python file full of small functions."""
    names = list(product(VERBS, NOUNS))
    random.shuffle(names)
    says = sentences(random)

    def function() -> str:
        verb, noun = names.pop()
        body = random.choice(BODIES).format(noun=noun, few=random.randrange(1, 9), n=random.randrange(10, 99))
        return f'def {verb}_{noun}({noun}):\n    """{next(says)}"""\n{body}\n\n'

    return fill(size, function)


def settings(random: Random, size: int) -> str:
    """The part of a TOML file that has a table for each partner."""
    number = 10

    def table() -> str:
        nonlocal number
        number += 1
        place = random.choice(PLACES)
        return (
            f"[partners.{place}-{number}]\n"
            f'folder = "in/{place}"\n'
            f"every_minutes = {random.randrange(5, 60, 5)}\n"
            f"skip_lines = {random.randrange(4)}\n"
            f'separator = "{random.choice(";|,")}"\n'
            f"send_summary = {random.choice(('true', 'false'))}\n\n"
        )

    return fill(size, table)


# What makes each type of file, and how many characters are about 3,000 tokens in it: a log takes more tokens than plain
# sentences of the same length. (Estimated with an old public tokenizer, corrected by the real counts of Tier 2's runs.)
FILE_TYPES = {".md": (document, 11_000), ".py": (module, 9_000), ".log": (log, 6_500), ".toml": (settings, 6_500)}


def file(random: Random, path: str) -> str:
    """A file of about 3,000 tokens, of the type that its name says."""
    make, size = FILE_TYPES[PurePosixPath(path).suffix]
    return make(random, size)

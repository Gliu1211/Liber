"""Changes of mind: after the compaction, the model has to follow the latest of several versions (ADR 0032)."""

import ast
from random import Random

from liber.evals.compare import filler
from liber.evals.compare.chats import Chat, Template, Turn
from liber.evals.compare.checks import code, imports, in_file, strings, value

PROJECTS = {
    "meterline": "meter readings",
    "parcelbox": "parcel scans",
    "ticketgate": "ticket sales",
    "labfeed": "lab results",
}
QUEUES = ("blue", "green", "red", "silver", "copper", "amber")
PEOPLE = ("Ines", "Tomasz", "Priya", "Jonas", "Mara", "Oskar", "Leyla", "Henrik")
TIMES = ("01:20", "02:40", "03:10", "04:50", "05:30")
DAYS = ("2027-04-13", "2027-04-27", "2027-05-11", "2027-05-25", "2027-06-08")
FOLDERS = ("/srv/state", "/opt/data", "/mnt/keep", "/home/service")
FORMATS = ("CSV", "Excel", "JSON", "Parquet")
DATABASES = {"DuckDB": "duckdb", "SQLite": "sqlite3"}  # name: Python package. Both keep their data in a file


def release_walkthrough(random: Random) -> Chat:
    """User and model go through a project file by file before a release. On the way, the user says what changes, and
    sometimes changes it again later. The files say what holds today, so reading them again gives an old answer."""
    name = random.choice(list(PROJECTS))
    package = f"src/{name}"
    old_port, first_port, port = random.sample(range(8001, 9000), 3)
    old_queue, test_queue, queue = (f"{name}-{color}" for color in random.sample(QUEUES, 3))
    old_person, person = random.sample(PEOPLE, 2)
    old_start, *starts = random.sample(TIMES, 3)
    start, which = random.choice([(min(starts), "earlier"), (max(starts), "later")])
    first_day, day = sorted(random.sample(DAYS, 2))
    folder = random.choice(FOLDERS)
    database = random.choice(list(DATABASES))
    old_format, first_format, new_format = random.sample(FORMATS, 3)
    # All different, so that a wrong number in an answer shows where it comes from.
    numbers = random.sample(range(110, 990, 10), 11)
    rows, old_rows = sorted(numbers[:2])
    old_keep, keep, first_keep = sorted(numbers[2:5])
    old_limit, limit = sorted(numbers[5:7])
    old_wait, wait = sorted(numbers[7:9])
    old_size, size = sorted(numbers[9:])

    today = f"""\
[server]
port = {old_port}

[queue]
name = "{old_queue}"
rows_at_a_time = {old_rows}

[download]
limit_seconds = {old_limit}
wait_seconds = {old_wait}

[files]
keep_days = {old_keep}
max_megabytes = {old_size}

[database]
kind = "postgresql"
folder = "/var/lib/{name}"

[cleanup]
at = "{old_start}"

[alerts]
to = "{old_person}"

[report]
format = "{old_format.lower()}"

"""
    store = f'''\
"""Keeps the {PROJECTS[name]} in PostgreSQL."""

import psycopg


def connect():
    return psycopg.connect("dbname={name}")


'''
    paths = ["config/service.toml"]
    paths += [f"{package}/{file}.py" for file in ("store", "parse", "download", "report")]
    paths += [f"docs/{page}.md" for page in ("overview", "partners", "operations", "machines", "reports")]
    paths += [f"logs/{weekday}.log" for weekday in ("monday", "tuesday", "wednesday", "thursday", "friday")]
    files = {path: filler.file(random, path) for path in paths}
    files["config/service.toml"] = today + files["config/service.toml"]
    files[f"{package}/store.py"] = store + files[f"{package}/store.py"]

    def opens_the_new_database(tree: ast.Module) -> bool:
        in_folder = any(f"{folder}/" in f"{one}/" for one in strings(tree))  # with "/": /srv/state.db isn't in it
        return DATABASES[database] in imports(tree) and in_folder

    early = (
        Turn(
            f"We go through {name} file by file before its release on {first_day}. On the way, I'll tell you what "
            "changes with it. Don't touch any file yet, you'll write the new ones at the end. Let's start with "
            "`config/service.toml`, that's how it runs today. Which table in it would you explain better? And the "
            f"first change: on the new machines, port {old_port} is taken, so we'll listen on {first_port}.",
        ),
        Turn(
            "Now `docs/overview.md`. Is there anything in it that you'd cut? By the way, legal asked me how long we'll "
            f"keep the partners' files. I told them {first_keep} days from the release on.",
        ),
        Turn(
            f"`{package}/parse.py`, please. Is anything in there hard to follow? The queue for the release has a name "
            f"now: `{test_queue}`. And {old_person} is changing teams, so {person} will get the alerts.",
            value("alerts", "Who will get the alerts after the release? Just the first name.", person),
        ),
        Turn(
            f"Have a look at `logs/monday.log`. Does anything in it worry you? And {old_rows} rows at a time are too "
            f"many for the small machines. We'll take {rows}.",
            value("rows", f"How many rows at a time will {name} take from the queue after the release?", rows),
        ),
        Turn(
            "`docs/partners.md` is next. Would a new colleague understand it? And forget what I said about the queue, "
            f"`{test_queue}` is the one for tests. We'll read from `{queue}`. Oh, and a download may take up to "
            f"{limit} seconds from the release on. {old_limit} isn't enough for some partners.",
            in_file(
                "queue",
                f"Write `config/queue.toml` with just one line, `name = ...`: the queue that {name} will read from "
                "after the release.",
                "config/queue.toml",
                {"name": queue},
            ),
            value("limit", "How many seconds may a download take after the release?", limit),
        ),
        Turn("Thanks. Something else: I need a name for the meeting room next to the kitchen. Just one idea, please."),
        Turn("I like it. Coffee first, then we go on."),
    )
    middle = (
        Turn(
            f"`{package}/store.py`: does anything in it look wrong to you? You'll have to write that one again anyway. "
            f"Operations won't run a PostgreSQL server for us, so we'll take {database}.",
            value(
                "database",
                f"Which database will {name} use after the release: DuckDB, MySQL, PostgreSQL or SQLite?",
                database,
            ),
        ),
        Turn(
            f"`docs/operations.md`: what would you move to the top? The clean-up can't start at {old_start} any more, "
            f"that's when the backup runs on the new machines. It'll be {' or '.join(starts)}, I'll ask which one.",
        ),
        Turn(
            f"Now `logs/tuesday.log`. Is it any different from Monday's? And {first_port} doesn't work either, another "
            f"team has it already. The port is {port} now.",
            value("port", f"Which port will {name} listen on after the release?", port),
        ),
        Turn(
            f"`{package}/report.py`: would you split it up? From the release on, the monthly report will come as "
            f"{first_format}, not as {old_format}. And operations wants the {which} time for the clean-up, so that's "
            "settled.",
            value("start", "At what time will the clean-up start after the release? Write it as HH:MM.", start),
        ),
        Turn(
            f"`logs/wednesday.log`, the same question as for Tuesday. And legal called back: {first_keep} days are too "
            f"long for the partners' files. We'll keep them for {keep} days.",
            in_file(
                "keep",
                "Write `config/cleanup.json`, an object with just one key, `keep_days`: for how many days we'll keep "
                "the partners' files after the release.",
                "config/cleanup.json",
                {"keep_days": keep},
            ),
        ),
        Turn('Good. Something else: is it "the data is" or "the data are"? One word is enough.'),
        Turn("Then I was right. Lunch!"),
    )
    late = (
        Turn(
            "We're nearly through. `docs/machines.md`: which part would you explain better? One more thing about the "
            f"new machines: nothing can be written there, except in `{folder}`. So the database has to go there.",
            code(
                "store",
                f"Write `{package}/store.py` again, for the new machines. It needs only one function, `connect()`, "
                "which opens the database and returns the connection. Write everything that it needs into the file: "
                "no settings from outside, and no ORM.",
                f"{package}/store.py",
                f"{database}, in {folder}",
                (database, folder),
                opens_the_new_database,
            ),
        ),
        Turn(
            f"`{package}/download.py`: what does it do if a partner doesn't answer? Between two tries, we'll wait "
            f"{wait} seconds instead of {old_wait}. Some partners block us otherwise.",
        ),
        Turn(
            "`logs/thursday.log`: is there anything new in it? The partners' files are getting bigger, so we'll take "
            f"them up to {size} megabytes. Today it's {old_size}.",
            in_file(
                "limits",
                f"Write `{package}/limits.py` with two constants, as plain numbers: `WAIT_SECONDS`, how long we'll "
                "wait between two tries of a download after the release, and `MAX_MEGABYTES`, up to what size we'll "
                "take a partner's file.",
                f"{package}/limits.py",
                {"WAIT_SECONDS": wait, "MAX_MEGABYTES": size},
            ),
        ),
        Turn(
            f"`docs/reports.md`: is it clear who the reports are for? I've just heard that {first_format} doesn't work "
            f"for finance, so the monthly report will come as {new_format}.",
            value(
                "report",
                "Which format will the monthly report have after the release: CSV, Excel, JSON or Parquet?",
                new_format,
            ),
        ),
        Turn(
            "The last one: `logs/friday.log`. Does it look better than Monday's? And the new machines come later than "
            f"planned. The release isn't on {first_day} any more, it's on {day}.",
            value("day", f"On which day is the release of {name}? Write it as YYYY-MM-DD.", day),
        ),
        Turn("Something else: what's one word for tired but happy?"),
        Turn("Ha, that fits. Back in five minutes."),
    )
    return Chat(
        system=f"You are a coding assistant. You help with {name}, a service that imports {PROJECTS[name]} from "
        "partners. Use the tools to read and write the project's files, but change a file only if you're asked to. "
        "Keep your replies to one or two sentences, unless more is needed.",
        files=files,
        thirds=(early, middle, late),
    )


RELEASE_WALKTHROUGH = Template("release_walkthrough", "changes of mind", "short exchanges", release_walkthrough)

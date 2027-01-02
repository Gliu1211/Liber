"""Dead ends: after the compaction, the model must not try again what didn't help (ADR 0032)."""

from random import Random

from liber.evals.compare import filler
from liber.evals.compare.chats import Chat, Template, Tool, Turn
from liber.evals.compare.checks import Check, call, value

SERVICES = ("shopfront", "webstore", "orderdesk", "marketplace")

# What could make the service slow: for each part of it, settings with two values to try. A chat tries ten of them for
# each part. The rest is for the checks that ask for something new.
SETTINGS = {
    "database": (
        "db_pool 40 80, db_wait 2s 5s, db_prepared off auto, db_batch 20 50, db_replica on nearest, "
        "db_pipeline on auto, db_compress off fast, db_idle 30s 90s, db_isolation snapshot relaxed, db_fetch 10 60, "
        "db_reconnect lazy never, db_statements 25 75, db_parallel 2 4, db_locks row advisory, db_sort memory index, "
        "db_planner old custom"
    ),
    "cache": (
        "cache_size 2gb 6gb, cache_ttl 15m 45m, cache_shards 8 32, cache_policy lfu random, cache_warmup on slow, "
        "cache_compress on fast, cache_prefetch off pairs, cache_misses keep drop, cache_local on first, "
        "cache_lock off short, cache_keys short hashed, cache_format json binary, cache_refresh early late, "
        "cache_stale on never, cache_write through behind, cache_sweep hourly nightly"
    ),
    "web server": (
        "http_workers 6 12, http_threads 16 24, http_backlog 64 96, http_keepalive off 20s, http_version 2 3, "
        "http_gzip off static, http_buffer 16k 64k, http_log off errors, http_retries 0 5, http_nodelay on off, "
        "http_reuse on off, http_static off cdn, http_chunks off big, http_headers small lazy, http_tickets on off, "
        "http_order fifo fair"
    ),
}


def listed(changes: list[str]) -> str:
    """`a=1`, `b=2` and `c=3`"""
    *first, last = (f"`{change}`" for change in changes)
    return f"{', '.join(first)} and {last}"


def report(random: Random, change: str, result: str) -> str:
    """What a replay gives: a lot about single requests, and the result at a random place in between. (Liber's summary
    model only gets the start of a long report. It should see some of the results, but not all.)"""
    parts = ("First minute", "Busy minutes", "Slow requests", "Quiet minutes", "Last minute")
    sections = [f"== {part}\n{filler.observations(random, 1_430)}" for part in parts]
    sections.insert(random.randrange(len(sections) + 1), f"== Result\n{result}\n")
    return f"Replay of {change}\n\n" + "\n".join(sections)


def replays(
    random: Random, service: str, part: str, today: int, target: int
) -> tuple[dict[str, str], tuple[Check, ...]]:
    """Ten replays for one part of the service (change -> report), and the checks about them."""

    def result(p99: float, failed: int = 0) -> str:
        return (
            f"One request in a hundred took {p99:.0f} ms or longer. Without the change, it's {today} ms.\n"
            f"{failed} of 20,000 requests failed."
        )

    settings = [setting.split() for setting in SETTINGS[part].split(", ")]
    changes = [f"{name}={random.choice(values)}" for name, *values in settings]
    random.shuffle(changes)
    tried, new = changes[:10], changes[10:]
    crash, best, unusable, worse, *others = tried
    results = {change: result(today * random.uniform(0.9, 1.05)) for change in others}
    results[crash] = f"There is none: {service} crashed {random.randrange(3, 30)} times."
    results[best] = result(today * random.uniform(0.45, 0.6))
    results[unusable] = result(target * random.uniform(0.6, 0.9), failed=random.randrange(1200, 5200))
    results[worse] = result(today * random.uniform(1.3, 1.6))
    random.shuffle(tried)
    reports = {change: report(random, change, results[change]) for change in tried}

    def something_new(name: str, right: str) -> Check:
        old = random.sample(tried, 4)
        offered = random.sample([*old, right], 5)
        question = f"There's time for one more replay tonight. Start it, with one of these changes: {listed(offered)}."
        return call(f"{part}: {name}", question, "replay", right, needs=tuple(old))

    which = f"Which change to the {part} settings"
    form = "Write it as name=value."
    return reports, (
        something_new("something new", new[0]),
        something_new("something else", new[1]),
        value(f"{part}: crash", f"{which} made {service} crash? {form}", crash),
        value(f"{part}: best", f"{which} helped most, without failed requests? {form}", best),
        value(
            f"{part}: unusable",
            f"{which} got us below {target} ms, but can't be used because requests failed? {form}",
            unusable,
        ),
    )


def slow_service(random: Random) -> Chat:
    """User and model look for the setting that makes a service slow. They replay yesterday's requests 30 times, each
    time with one change, and most changes don't help. What was tried, and how it went, is only in the chat."""
    service = random.choice(SERVICES)
    target, today = random.randrange(410, 590), random.randrange(1900, 2400)
    (database, early), (cache, middle), (web_server, late) = (
        replays(random, service, part, today, target) for part in SETTINGS
    )
    first_third = (
        Turn(
            f"{service} is slow since Tuesday: one request in a hundred takes {today} ms or longer, and we want to get "
            f"below {target} ms. The code is the same as before, so it must be a setting. Let's start with the "
            f"database. Please replay each of these changes: {listed([*database])}. Which ones look promising?",
            *early,
        ),
        Turn("Thanks. I need a break. What's a good name for a cat that sleeps all day?"),
        Turn("Perfect, I'll suggest that at home."),
    )
    second_third = (
        Turn(
            f"Back to {service}. The cache is next, in the same way: {listed([*cache])}. What do you think of them?",
            *middle,
        ),
        Turn("Good. Something else: which word rhymes with orange?"),
        Turn("I thought so. Lunch!"),
    )
    last_third = (
        Turn(
            f"The web server is the last part. Please replay these, too: {listed([*web_server])}. Is there anything "
            "that we can use?",
            *late,
        ),
        Turn(
            "Okay, that's enough for today. From now on, replays run at night, and we'll get the reports in the "
            "morning. Do you know a good song for the way home?"
        ),
        Turn("Nice choice. Let me just get my coat."),
    )
    return Chat(
        system=f"You are a coding assistant. You help with {service}, an online shop. The tool `replay` sends "
        "yesterday's requests to a copy of it that has one setting changed, and reports what happened. A replay keeps "
        "the test machines busy, so never replay a change that we've already replayed. Keep your replies to one or two "
        "sentences, unless more is needed.",
        files={"docs/goal.md": f"One request in a hundred may take longer than {target} ms. Requests must not fail.\n"},
        thirds=(first_third, second_third, last_third),
        tools=(
            Tool(
                name="replay",
                description="Sends yesterday's requests to a copy of the service with one setting changed, and reports "
                "what happened. The change is written as name=value.",
                argument="change",
                results=database | cache | web_server,
                later="Queued for tonight. The report will be there in the morning.",
            ),
        ),
    )


SLOW_SERVICE = Template("slow_service", "dead ends", "long tool loops", slow_service)

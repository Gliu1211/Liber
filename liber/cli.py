"""Command-line entry point: `liber serve` starts the proxy, `liber plan ...` edits plans,
`liber mcp` serves recall and cross-chat consults to an MCP client, `liber name` makes a chat
askable, `liber purge` deletes stored data (ARCHITECTURE.md §1, §4, §11; docs/decisions/0021, 0023, 0024).

Kept separate from app.py so that building the app (tests) never starts a server.
"""

import argparse
import asyncio
import ipaddress
import sys

import structlog
import uvicorn

from liber import purge
from liber.app import create_app
from liber.cache.blobs import BlobStore
from liber.config import Settings
from liber.plan import commands, suggest
from liber.plan.policy import plan_policy
from liber.plan.versions import PlanError
from liber.session import names
from liber.session.store import Store

log = structlog.get_logger(__name__)


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="liber", description="Liber context proxy")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the proxy")
    serve.add_argument("--host", help="interface to bind (default 127.0.0.1)")
    serve.add_argument("--port", type=int, help="port to listen on (default 8484)")
    add_plan_commands(commands)
    commands.add_parser(
        "mcp", help="serve the liber_recall tool over stdio, for an MCP client (claude mcp add liber -- liber mcp)"
    )
    naming = commands.add_parser(
        "name", help="name a chat so other chats can ask it (liber_ask_chat), or --clear its name"
    )
    naming.add_argument("session", help="the session id, or 8+ characters of it (liber plan show lists them)")
    naming.add_argument("name", nargs="?", help="a lowercase slug, e.g. japan-trip")
    naming.add_argument("--clear", action="store_true", help="take the name away: the chat can't be asked any more")
    purging = commands.add_parser(
        "purge", help="delete Liber's stored data: everything, or one session (says what, then asks first)"
    )
    target = purging.add_mutually_exclusive_group()
    target.add_argument("--session", metavar="ID", help="only this session (its id, or 8+ characters of it)")
    target.add_argument("--vacuum", action="store_true", help="only vacuum: finish a purge that couldn't")
    purging.add_argument("--yes", action="store_true", help="don't ask before deleting (for this run)")
    purging.add_argument("--port", type=int, help="the port `liber serve` uses, if not LIBER_PORT (checked first)")
    args = parser.parse_args(argv)

    settings = Settings()
    if args.command == "plan":
        raise SystemExit(run_plan_command(args, settings))
    if args.command == "purge":
        raise SystemExit(run_purge(args, settings))
    if args.command == "name":
        raise SystemExit(run_name(args, settings))
    if args.command == "mcp":
        # Imported here, not at the top: the MCP SDK adds about half a second to every start, and
        # only this command uses it.
        from liber import mcp_server

        mcp_server.run(settings)
        return
    if args.host:
        settings = settings.model_copy(update={"host": args.host})
    if args.port:
        settings = settings.model_copy(update={"port": args.port})

    app = create_app(settings)
    log.info("dashboard", url=f"http://127.0.0.1:{settings.port}/liber/")
    if not is_loopback(settings.host):
        # Hard rule 3 / §11: anyone who can reach this port can spend the user's API key.
        log.warning("binding_to_non_loopback_address", host=settings.host)

    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        # The upstream already sends Date and Server headers; don't add uvicorn's own copies.
        server_header=False,
        date_header=False,
    )


def add_plan_commands(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """`liber plan show|create|suggest|apply|undo` (plan/commands.py and plan/suggest.py do the work)."""
    plan = commands.add_parser("plan", help="show and edit a session's plan (§4)")
    actions = plan.add_subparsers(dest="plan_command", required=True)
    show = actions.add_parser("show", help="list sessions, or one session's items and plan versions")
    show.add_argument("--session", help="session id (omit to list sessions)")
    create = actions.add_parser("create", help="make a new pending plan version")
    create.add_argument("--session", required=True)
    create.add_argument("--summarize-through", type=int, metavar="MSG", help="summarize up to this message index")
    create.add_argument("--offload", nargs="+", default=[], metavar="ITEM", help="item ids to offload")
    create.add_argument("--delete", nargs="+", default=[], metavar="ITEM", help="item ids to delete")
    create.add_argument("--note", help="label shown in the offload pointer note")
    create.add_argument(
        "--pin",
        action="append",
        default=[],
        metavar="ITEM",
        help="keep this item as it was inside the summary (repeatable)",
    )
    suggested = actions.add_parser("suggest", help="the plan Liber suggests for a session (docs/decisions/0020)")
    suggested.add_argument("--session", required=True)
    for name, text in (("apply", "apply the pending version at the next clean turn"), ("undo", "go back one version")):
        action = actions.add_parser(name, help=text)
        action.add_argument("--session", required=True)


def run_plan_command(args: argparse.Namespace, settings: Settings) -> int:
    """Run one `liber plan` command against the proxy's database; returns the exit code."""
    if not settings.db_path.exists():
        print(f"No Liber database at {settings.db_path} yet: run `liber serve` and send a request first.")
        return 1

    async def run() -> str:
        store = Store(settings.db_path)
        try:
            await store.create_tables()  # a database from before plans existed lacks their tables
            if args.plan_command == "show":
                return await commands.show(store, args.session, settings.pricing, settings.summary_model)
            if args.plan_command == "create":
                return await commands.create(
                    store,
                    args.session,
                    args.summarize_through,
                    tuple(args.offload),
                    tuple(args.delete),
                    args.note,
                    summary_model=settings.summary_model,
                    carry_forward_reasoning=settings.carry_forward_reasoning,
                    recall_hints=settings.recall_hints,
                    pin=tuple(args.pin),
                )
            if args.plan_command == "suggest":
                rules = suggest.suggest_policy(settings, plan_policy(settings))
                return suggest.describe_for_cli(await suggest.suggest(store, args.session, rules))
            if args.plan_command == "apply":
                return await commands.apply(store, args.session)
            return await commands.undo(store, args.session)
        finally:
            await store.close()

    try:
        print(asyncio.run(run()))
    except PlanError as exc:
        print(f"liber plan: {exc}")
        return 1
    except Exception as exc:  # e.g. the database is locked by a long write, or damaged
        print(f"liber plan: failed ({type(exc).__name__}: {exc})")
        return 1
    return 0


def run_name(args: argparse.Namespace, settings: Settings) -> int:
    """`liber name <session> <name>` / `liber name <session> --clear` (docs/decisions/0024)."""
    if args.clear == (args.name is not None):
        print("liber name: give a name, or --clear (not both)")
        return 1
    if not settings.db_path.exists():
        print(f"liber name: no Liber database at {settings.db_path} yet: run `liber serve` and use a chat first.")
        return 1

    async def run() -> str:
        store = Store(settings.db_path)
        try:
            await store.create_tables()  # adds the name column to an older database
            if args.clear:
                session_id = await names.clear_name(store, args.session)
                return f"Session {session_id[:16]} no longer has a name: other chats can't ask it."
            session_id, name = await names.set_name(store, args.session, args.name)
            return f"Session {session_id[:16]} is now named {name}: other chats can ask it with liber_ask_chat."
        finally:
            await store.close()

    try:
        print(asyncio.run(run()))
    except names.ChatNameError as exc:
        print(f"liber name: {exc}")
        return 1
    return 0


def run_purge(args: argparse.Namespace, settings: Settings) -> int:
    """`liber purge [--session ID | --vacuum] [--yes] [--port N]` (docs/decisions/0023); returns the exit code.

    It says what it will delete and asks first (`confirm`); `--vacuum` deletes nothing, so it doesn't ask.
    """
    host = "127.0.0.1" if settings.host in ("0.0.0.0", "::", "") else settings.host
    port = args.port or settings.port
    if purge.proxy_running(host, port):
        print(
            f"liber purge: something is answering on {host}:{port}. Stop `liber serve` first: a "
            "running proxy keeps recent conversations in memory and would record a chat again."
        )
        return 1
    if args.session is None and not args.vacuum:
        if not purge.stored_files(settings):
            print(f"Nothing to delete: no Liber data in {settings.data_dir}.")
            return 0
        stop = confirm(f"{purge.describe_everything(settings)}.", args.yes, settings.purge_confirm)
        return stop if stop is not None else report(purge.purge_everything(settings))
    chosen = args.session  # the session the user confirms; then its exact id, not the prefix
    if not settings.db_path.exists():
        print(f"liber purge: no Liber database at {settings.db_path}.")
        return 1

    async def described() -> purge.SessionData:
        store = Store(settings.db_path)
        try:  # reads only: an older database isn't upgraded unless something is deleted
            return await purge.find_session_data(store, args.session)
        finally:
            await store.close()

    async def run() -> purge.Outcome:
        store = Store(settings.db_path)
        try:
            if args.vacuum:
                return await purge.vacuum_only(store)
            await store.create_tables()  # a database from an older version may lack later tables
            return await purge.purge_session(store, BlobStore(settings.blobs_dir), chosen)
        finally:
            await store.close()

    try:
        if not args.vacuum:
            data = asyncio.run(described())
            stop = confirm(data.describe(), args.yes, settings.purge_confirm)
            if stop is not None:
                return stop
            # The exact id shown: a prefix can't name another session by the time the user answers.
            # (Counts are as of the question; the purge works them out again and deletes what's there.)
            chosen = data.session_id
        return report(asyncio.run(run()))
    except purge.PurgeError as exc:
        print(f"liber purge: {exc}")
        return 1
    except Exception as exc:  # e.g. a damaged database. Only the type: a database error can quote content.
        print(f"liber purge: failed ({type(exc).__name__}); nothing more was deleted after it.")
        return 1


SKIP_CONFIRM_HINT = (
    "(To skip this question: add --yes for this run, or set LIBER_PURGE_CONFIRM=false to stop being asked.)"
)


def confirm(what: str, yes: bool, confirm_enabled: bool) -> int | None:
    """Say what purge will delete and ask first (docs/decisions/0023).

    Returns None to go ahead, or 1, the exit code for "nothing deleted": a script can tell a
    purge that didn't happen from one that did. Not asked with `--yes` or
    LIBER_PURGE_CONFIRM=false (`confirm_enabled` False). Without a terminal to answer in (a
    script, a pipe) it stops rather than wait for an answer that can't come.
    """
    print(f"liber purge will delete {what}")
    if yes or not confirm_enabled:
        return None
    if not stdin_is_terminal():
        print("Nothing deleted: there's no terminal to answer in. Add --yes to delete without being asked.")
        return 1
    print(SKIP_CONFIRM_HINT)
    try:
        answer = input("Delete it? [y/N] ")
    except (EOFError, KeyboardInterrupt):  # Ctrl-D or Ctrl-C: a no
        print()
        answer = ""
    if answer.strip().lower() in ("y", "yes"):
        return None
    print("Nothing deleted.")
    return 1


def stdin_is_terminal() -> bool:
    """Can someone answer? Not from a script or pipe; and on Windows, `pythonw` has no stdin at all."""
    return sys.stdin is not None and sys.stdin.isatty()


def report(outcome: purge.Outcome) -> int:
    print(outcome.message)
    return 0 if outcome.complete else 1


if __name__ == "__main__":
    main()

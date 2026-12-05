"""Command-line entry point: `liber serve` starts the proxy, `liber plan ...` edits plans,
`liber mcp` serves the recall tool to an MCP client, `liber purge` deletes stored data
(ARCHITECTURE.md §1, §4, §11; docs/decisions/0021, 0023).

Kept separate from app.py so that building the app (tests) never starts a server.
"""

import argparse
import asyncio
import ipaddress

import structlog
import uvicorn

from liber import purge
from liber.app import create_app
from liber.cache.blobs import BlobStore
from liber.config import Settings
from liber.plan import commands, suggest
from liber.plan.policy import plan_policy
from liber.plan.versions import PlanError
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
    purging = commands.add_parser(
        "purge", help="delete Liber's stored data: everything, or one session (says what first; --yes deletes)"
    )
    purging.add_argument("--session", metavar="ID", help="only this session (its id, or 8+ characters of it)")
    purging.add_argument("--yes", action="store_true", help="delete it (without this, only say what would go)")
    args = parser.parse_args(argv)

    settings = Settings()
    if args.command == "plan":
        raise SystemExit(run_plan_command(args, settings))
    if args.command == "purge":
        raise SystemExit(run_purge(args, settings))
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


def run_purge(args: argparse.Namespace, settings: Settings) -> int:
    """`liber purge [--session ID] [--yes]` (docs/decisions/0023); returns the exit code."""
    host = "127.0.0.1" if settings.host in ("0.0.0.0", "::", "") else settings.host
    if purge.proxy_running(host, settings.port):
        print(
            f"liber purge: something is answering on {host}:{settings.port}. Stop `liber serve` first: a "
            "running proxy keeps recent conversations in memory and would record a chat again."
        )
        return 1
    if args.session is None:
        if not purge.stored_files(settings):
            print(purge.describe_everything(settings))
            return 0
        if not args.yes:
            print(f"Would delete {purge.describe_everything(settings)} Run again with --yes to delete it.")
            return 0
        print(purge.purge_everything(settings))
        return 0
    if not settings.db_path.exists():
        print(f"liber purge: no Liber database at {settings.db_path}, so no session {args.session}.")
        return 1

    async def run() -> str:
        store = Store(settings.db_path)
        try:
            await store.create_tables()  # a database from an older version may lack later tables
            if not args.yes:
                data = await purge.find_session_data(store, args.session)
                return f"Would delete {data.describe()} Run again with --yes to delete it."
            return await purge.purge_session(store, BlobStore(settings.blobs_dir), args.session)
        finally:
            await store.close()

    try:
        print(asyncio.run(run()))
    except purge.PurgeError as exc:
        print(f"liber purge: {exc}")
        return 1
    except Exception as exc:  # e.g. a damaged database
        print(f"liber purge: failed ({type(exc).__name__}: {exc})")
        return 1
    return 0


if __name__ == "__main__":
    main()

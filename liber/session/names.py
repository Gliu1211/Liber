"""Chat names: how a chat becomes addressable by other chats (docs/decisions/0024).

A chat (a session, D7) has no name until its owner gives it one:

    liber name <session-id-or-prefix> japan-trip
    liber name <session-id-or-prefix> --clear

Naming is the opt-in: only named chats are listed by `liber_list_chats` and can be asked with
`liber_ask_chat`. A session id is never an address; an id prefix only finds the session to name.

Names are lowercase slugs (letters, digits and hyphens, at most 40 characters, starting with a
letter or digit), unique across sessions. Uniqueness is checked inside the write lock and backed
by a unique index (store.SessionRecord), so two `liber name` runs can't both take one name.
"""

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from liber.session.store import BranchRecord, RequestRecord, SessionRecord, Store

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
SHORTEST_PREFIX = 8  # a session id prefix shorter than this is too easy to get wrong


class ChatNameError(ValueError):
    """A name or address that doesn't work; the message says why, for the user or the model."""


def checked_name(name: str) -> str:
    """`name` lowercased, if it's a slug Liber accepts."""
    slug = name.strip().lower()
    if not SLUG.fullmatch(slug):
        raise ChatNameError(
            f"{name!r} isn't a chat name: use lowercase letters, digits and hyphens, starting with a "
            "letter or digit, at most 40 characters (e.g. japan-trip)"
        )
    return slug


def like_prefix(text: str) -> str:
    """A LIKE pattern for "starts with `text`", with LIKE's wildcards in `text` taken literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def find_session(db: Session, given: str) -> str:
    """The session `given` names: its full id, or a prefix of 8+ characters only one session has."""
    if db.get(SessionRecord, given) is not None:
        return given
    if len(given) < SHORTEST_PREFIX:
        raise ChatNameError(f"no session {given!r} (give the full id, or at least {SHORTEST_PREFIX} characters of it)")
    found = list(
        db.scalars(select(SessionRecord.id).where(SessionRecord.id.like(like_prefix(given), escape="\\")).limit(2))
    )
    if not found:
        raise ChatNameError(f"no session starts with {given!r}")
    if len(found) > 1:
        raise ChatNameError(f"more than one session starts with {given!r}: give more of the id")
    return found[0]


def find_named(db: Session, given: str) -> SessionRecord:
    """The named chat `given` addresses: its exact name, or a prefix of one name only.

    Unnamed chats are never found, by id or otherwise: naming is the opt-in to being asked.
    """
    wanted = given.strip().lower()
    exact = db.scalars(select(SessionRecord).where(SessionRecord.name == wanted)).first()
    if exact is not None:
        return exact
    found = (
        list(
            db.scalars(
                select(SessionRecord)
                .where(SessionRecord.name.like(like_prefix(wanted), escape="\\"))
                .order_by(SessionRecord.name)
                .limit(2)
            )
        )
        if wanted
        else []
    )
    if not found:
        raise ChatNameError(f"no chat named {given!r}; liber_list_chats lists the chats that can be asked")
    if len(found) > 1:
        raise ChatNameError(
            f"more than one chat starts with {given!r} ({found[0].name}, {found[1].name}, ...): give the full name"
        )
    return found[0]


def set_name_now(db: Session, given: str, name: str) -> tuple[str, str]:
    session_id = find_session(db, given)
    slug = checked_name(name)
    owner = db.scalars(select(SessionRecord.id).where(SessionRecord.name == slug)).first()
    if owner is not None and owner != session_id:
        raise ChatNameError(f"{slug!r} is already the name of session {owner[:16]}; choose another")
    record = db.get(SessionRecord, session_id)
    assert record is not None  # find_session found it in this same transaction
    record.name = slug
    return session_id, slug


async def set_name(store: Store, given: str, name: str) -> tuple[str, str]:
    """Name the session `given` (its id or an 8+ character prefix); returns (session id, name)."""
    try:
        return await store.run(lambda db: set_name_now(db, given, name), immediate=True)
    except IntegrityError as exc:  # the unique index: another process took the name meanwhile
        raise ChatNameError(f"{name.strip().lower()!r} was just taken by another session; choose another") from exc


async def clear_name(store: Store, given: str) -> str:
    """Take the session's name away (it can't be asked any more); returns its id."""

    def clear(db: Session) -> str:
        session_id = find_session(db, given)
        record = db.get(SessionRecord, session_id)
        assert record is not None
        record.name = None
        return session_id

    return await store.run(clear, immediate=True)


@dataclass(frozen=True)
class NamedChat:
    session_id: str
    name: str
    last_used: datetime | None  # the latest use of any of its branches
    model: str | None  # of its latest recorded request


def named_chats(db: Session) -> list[NamedChat]:
    """Every named chat, most recently used first."""
    last_used = (
        select(BranchRecord.session_id, func.max(BranchRecord.last_seen_at).label("last_used"))
        .group_by(BranchRecord.session_id)
        .subquery()
    )
    rows = db.execute(
        select(SessionRecord.id, SessionRecord.name, last_used.c.last_used)
        .outerjoin(last_used, last_used.c.session_id == SessionRecord.id)
        .where(SessionRecord.name.is_not(None))
    ).all()
    chats = []
    for session_id, name, used in rows:
        model = db.scalars(
            select(RequestRecord.model)
            .where(RequestRecord.session_id == session_id, RequestRecord.model.is_not(None))
            .order_by(RequestRecord.id.desc())
        ).first()
        chats.append(NamedChat(session_id, name, used, model))
    return sorted(chats, key=lambda chat: chat.last_used.timestamp() if chat.last_used else 0.0, reverse=True)

"""Small helpers shared across test layers."""

import annotationlib
import dataclasses
import inspect
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg

from confiture.core.schema_model import Routine
from confiture.core.type_lattice import signature_from_type_names

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

#: The extension the ``body`` lint family needs. No stock PostgreSQL carries it.
PLPGSQL_CHECK = "plpgsql_check"

_PLPGSQL_CHECK_URL: list[str | None] = []

#: The checked-in desired state: what ``fraiseql compile --emit-ddl`` wrote (issue #196).
DESIRED_STATE = Path(__file__).parent / "fixtures" / "desired_state"
EMIT_DDL = DESIRED_STATE / "emit_ddl"


def artifact_with_localized_index(directory: Path) -> Path:
    """A copy of the emit-ddl artifact in *directory* with the localized-field index beside it.

    ``fraiseql compile`` prints that index for the deployer to create and ``--emit-ddl`` does
    not carry it: it indexes ``tv_product``, a relation the artifact does not declare (#679).
    """
    shutil.copytree(EMIT_DDL, directory)
    shutil.copy(DESIRED_STATE / "localized_index.sql", directory / "90_indexes.sql")
    return directory


def strip_ansi(text: str) -> str:
    """Remove ANSI colour codes (Rich forces them when ``GITHUB_ACTIONS`` is set)."""
    return _ANSI_RE.sub("", text)


def plpgsql_check_url() -> str | None:
    """A reachable server whose PostgreSQL carries ``plpgsql_check``, or ``None``.

    The ``body`` family needs one, and only the dedicated CI leg has it: CI's
    ``postgres:15``, the compose stack's ``postgres:16-alpine`` and a stock
    local install all lack the extension, so every other run of these tests
    exercises the skip path instead. ``CONFITURE_TEST_DB_URL`` is the one place
    a server URL comes from; an unset variable means "no server was
    asked for", which is not a failure.

    Probed once per session — the answer cannot change mid-run, and a server
    that is not there must not be dialled once per test.
    """
    if not _PLPGSQL_CHECK_URL:
        _PLPGSQL_CHECK_URL.append(_probe(os.getenv("CONFITURE_TEST_DB_URL")))
    return _PLPGSQL_CHECK_URL[0]


def _probe(url: str | None) -> str | None:
    if not url:
        return None
    try:
        with psycopg.connect(url, connect_timeout=5) as connection:
            available = connection.execute(
                "SELECT 1 FROM pg_available_extensions WHERE name = %s", (PLPGSQL_CHECK,)
            ).fetchone()
    except psycopg.Error, OSError:
        return None
    return url if available else None


def routine(name: str, *types: str, schema: str = "public", body: str | None = None) -> Routine:
    """A ``schema_model.Routine`` with its arguments spelled as a catalogue spells them.

    The detectors read routines from the model on both sides; a test that states a
    routine's arguments as text is stating them the way ``format_type`` would.
    """
    return Routine(
        name=name,
        schema=schema,
        signature=", ".join(types),
        signature_key=signature_from_type_names(types),
        body=body,
    )


def routines(bodies: dict[str, str | None]) -> list[Routine]:
    """``{"schema.name(type,…)": body}`` as routines — the shape body-drift tests state."""
    found: list[Routine] = []
    for key, body in bodies.items():
        qualified, _, arguments = key.partition("(")
        schema, _, name = qualified.rpartition(".")
        types = [t for t in arguments.rstrip(")").split(",") if t]
        found.append(routine(name, *types, schema=schema or "public", body=body))
    return found


def string_signature(obj: Callable[..., Any]) -> inspect.Signature:
    """*obj*'s signature with each annotation as its source text, never evaluated.

    Python 3.14 evaluates an annotation when it is read (PEP 649); a reader that
    pins the *text* a signature declares asks for it (``Format.STRING``), and gets
    the text ``from __future__ import annotations`` used to produce.
    """
    return inspect.signature(obj, annotation_format=annotationlib.Format.STRING)


def string_annotations(obj: Any) -> dict[str, str]:
    """*obj*'s own annotations as source text (a class's own fields, not its bases')."""
    return annotationlib.get_annotations(obj, format=annotationlib.Format.STRING)


def field_annotations(cls: type) -> tuple[tuple[str, str], ...]:
    """Each dataclass field of *cls*, in order, with its annotation's source text.

    ``dataclasses.fields`` says which fields and in what order; each text is read
    from the class that declares the field, since a field's ``type`` is a value now.
    """
    texts: dict[str, str] = {}
    for klass in reversed(cls.__mro__):
        if dataclasses.is_dataclass(klass):
            texts.update(string_annotations(klass))
    return tuple((f.name, texts[f.name]) for f in dataclasses.fields(cls))

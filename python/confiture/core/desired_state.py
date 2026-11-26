"""Where ``migrate diff`` reads its desired state from (issue #196).

The target of a diff is a hand-authored SQL file, the canonical desired-state
artifact ``fraiseql compile --emit-ddl <dir>`` writes (a directory of DDL files,
one per type), or an environment's build — the tree ``confiture build --env``
selects, which is how an artifact composed through ``include_dirs`` is read. A
pipeline hands the same text over on stdin. Each
source yields DDL text; the differ parses it the same way whatever the source
and never learns what an artifact is. ``describe()`` is what ``--format json``
reports as ``source``.

The one thing a source checks is the format an emit-ddl file declares on its
first line, ``-- fraiseql emit-ddl format N``: confiture reads
``EMIT_DDL_FORMATS``, and a file declaring another format is refused
(``SCHEMA_207``) rather than diffed as if nothing had changed. A file without
that line is read as it is.
"""

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Protocol

from confiture.core.builder import files_under
from confiture.core.schema_read import Segment, joined
from confiture.core.schema_sources import env_segments
from confiture.exceptions import SchemaError

STDIN = "-"

#: The ``fraiseql compile --emit-ddl`` formats confiture reads.
EMIT_DDL_FORMATS = (1, 2)

#: What an emit-ddl file's first line says before its format number. A fixed
#: line the emitter writes, recognised whole: no comment is lexed here.
EMIT_DDL_HEADER = "-- fraiseql emit-ddl format "


def checked(segment: Segment) -> Segment:
    """``segment``, once its emit-ddl format, if it declares one, is one confiture reads."""
    first_line = segment.text.partition("\n")[0].rstrip()
    if not first_line.startswith(EMIT_DDL_HEADER):
        return segment
    declared = first_line.removeprefix(EMIT_DDL_HEADER)
    if declared.isdigit() and int(declared) in EMIT_DDL_FORMATS:
        return segment
    where = segment.file if segment.file is not None else "stdin"
    readable = " and ".join(str(n) for n in EMIT_DDL_FORMATS)
    raise SchemaError(
        f"{where} is a fraiseql emit-ddl format {declared} file; "
        f"confiture reads formats {readable}",
        error_code="SCHEMA_207",
        resolution_hint="Upgrade confiture to a release that reads this format, or emit "
        "the DDL with a fraiseql-cli that writes one of the formats above.",
    )


class DesiredStateSource(Protocol):
    """A desired state the differ can compare against."""

    def segments(self) -> list[Segment]:
        """The DDL, file by file, in the order it is read."""

    def read(self) -> str:
        """The DDL text: :meth:`segments` joined."""

    def describe(self) -> dict[str, str]:
        """``{"kind": …, "path": …}`` for the JSON payload."""


@dataclass(frozen=True)
class SqlFileSource:
    """DDL from a file, a directory read as a tree (every ``.sql`` under it, by path) or stdin."""

    target: str
    kind: ClassVar[str] = "sql"

    def describe(self) -> dict[str, str]:
        return {"kind": self.kind, "path": self.target}

    def read(self) -> str:
        return joined(self.segments())

    def segments(self) -> list[Segment]:
        if self.target == STDIN:
            return [checked(Segment(None, sys.stdin.read()))]
        path = Path(self.target)
        if path.is_dir():
            files = files_under(path)
            if not files:
                raise SchemaError(
                    f"No .sql files in desired-state directory {path}",
                    error_code="SCHEMA_201",
                    resolution_hint="Point --to at a directory of DDL files "
                    "(e.g. the output of `fraiseql compile --emit-ddl`) or at one SQL file.",
                )
            return [checked(Segment(f, f.read_text())) for f in files]
        if not path.exists():
            raise SchemaError(
                f"Desired-state file not found: {path}",
                error_code="SCHEMA_201",
                resolution_hint="Check the path passed to --to / --from.",
            )
        return [checked(Segment(path, path.read_text()))]


@dataclass(frozen=True)
class EnvSource:
    """DDL from an environment's build: the files ``confiture build --env`` selects, in its order."""

    env: str
    kind: ClassVar[str] = "env"

    def describe(self) -> dict[str, str]:
        return {"kind": self.kind, "path": self.env}

    def read(self) -> str:
        return joined(self.segments())

    def segments(self) -> list[Segment]:
        return env_segments(self.env)


def load_desired_state(spec: str) -> DesiredStateSource:
    """The source for a ``--to`` / ``--from`` value: ``-`` (stdin), a directory or a file."""
    return SqlFileSource(spec)

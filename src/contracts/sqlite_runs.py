"""Run one scheduled SQLite experiment in a fresh interpreter and observe it independently."""
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from . import outbox_db, protocol
from .race_checks import require, reset, same


def execute(plan, files, database, worker):
    record = dict(plan=plan, initial=None, headers=[], events=[], final=None, error=None)
    try:
        outbox_db.initialize(database, plan["run"])
        record["initial"] = outbox_db.read(database)
        require(same(record["initial"], reset(plan["run"])), "unconfirmed initial state")
        with TemporaryDirectory(prefix="sqlite-run-") as directory:
            for name, data in files.items():
                (Path(directory) / name).write_bytes(data)
            command = (sys.executable, "-I", "-B", "-S", str(Path(directory) / worker),
                       str(database))
            adapter = protocol.Adapter("python", plan["revision"], command, timeout=9)
            raw, error = protocol.execute(adapter, plan["run"], plan["variant"], [[plan]], environment={})
            record["error"] = error
            for index, line in enumerate(raw.splitlines()):
                record["headers" if index < 2 else "events"].append(protocol.decode(line))
            require(all((Path(directory) / name).read_bytes() == data for name, data in files.items()),
                    "working copy changed")
    except (OSError, sqlite3.Error, ValueError, RecursionError) as error:
        record["error"] = str(error)
    record["final"] = outbox_db.read(database, plan["deny_read"])
    return record

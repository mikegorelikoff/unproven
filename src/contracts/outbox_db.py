"""Owned SQLite fixture. The verifier never takes a database filename from the program."""
from contextlib import closing
import sqlite3


SCHEMA = """
CREATE TABLE inventory(run TEXT PRIMARY KEY, stock INTEGER NOT NULL) STRICT;
CREATE TABLE debits(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL REFERENCES inventory(run),
  key TEXT NOT NULL, units INTEGER NOT NULL, tx TEXT UNIQUE NOT NULL, call TEXT NOT NULL
) STRICT;
CREATE TABLE outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL REFERENCES inventory(run),
  key TEXT NOT NULL, tx TEXT NOT NULL, call TEXT NOT NULL,
  debit_tx TEXT NOT NULL REFERENCES debits(tx)
) STRICT;
"""
QUERIES = {
    "inventory": "SELECT run, stock FROM inventory ORDER BY run",
    "debits": "SELECT id, run, key, units, tx, call FROM debits ORDER BY id",
    "outbox": "SELECT id, run, key, tx, call, debit_tx FROM outbox ORDER BY id",
}


def initialize(path, run):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        db.execute("INSERT INTO inventory VALUES(?,3)", (run,))
        db.commit()


def read(path, deny=None):
    """One read-only snapshot across tables. Preserve unrelated facts on denial."""
    result = {}
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            if deny:
                def authorize(action, table, column, database, source):
                    if action == sqlite3.SQLITE_READ and deny in ("all", table):
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                db.set_authorizer(authorize)
            db.execute("BEGIN")
            for name, query in QUERIES.items():
                try:
                    rows = [dict(row) for row in db.execute(query)]
                    result[name] = dict(rows=rows)
                except sqlite3.Error as error:
                    result[name] = dict(reason=str(error))
    except sqlite3.Error as error:
        return {name: dict(reason=str(error)) for name in QUERIES}
    return result

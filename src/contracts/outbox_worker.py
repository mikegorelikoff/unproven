"""One synchronous service call. Invoked in an isolated interpreter on a trusted file."""
from contextlib import closing
import json
from pathlib import Path
import runpy
import sqlite3
import sys


def service_access(action, *_):
    # Only the driver may finish or replace the transaction named by the request.
    if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class Transaction:
    def __init__(self, connection, request, program):
        self.db = connection
        self.request = request
        self.program = program
        self.visits = []

    def exists(self, key):
        return self.db.execute("SELECT 1 FROM debits WHERE run=? AND key=?",
                               (self.request["run"], key)).fetchone() is not None

    def debit(self, key, units):
        self.db.execute("UPDATE inventory SET stock=stock-? WHERE run=?", (units, self.request["run"]))
        self.db.execute("INSERT INTO debits(run,key,units,tx,call) VALUES(?,?,?,?,?)",
                        (self.request["run"], key, units, self.request["tx"], self.request["call"]))

    def enqueue(self, key):
        self.db.execute("""INSERT INTO outbox(run,key,tx,call,debit_tx)
                           SELECT run,key,?,?,tx FROM debits WHERE run=? AND key=?""",
                        (self.request["tx"], self.request["call"], self.request["run"], key))

    def checkpoint(self):
        caller = sys._getframe(1)
        if caller.f_code.co_filename == str(self.program):
            counts = self.db.execute("SELECT (SELECT count(*) FROM debits), (SELECT count(*) FROM outbox)")
            debits, rows = counts.fetchone()
            self.visits.append(dict(line=caller.f_lineno, debits=debits, rows=rows))


def main():
    program, database = map(Path, sys.argv[1:])
    packet = json.loads(sys.stdin.readline())
    request, = packet["steps"]
    if request["run"] != packet["run"]:
        raise ValueError("wrong run")
    handler = runpy.run_path(str(program))["reserve"]
    common = {k: request[k] for k in ("run", "call", "tx", "step", "key", "trace")}
    print(json.dumps(dict(common, type="capabilities", version=1, observer="sqlite")))
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, isolation_level=None,
                                 timeout=1)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        tx = Transaction(db, request, program)
        try:
            db.set_authorizer(service_access)
            try:
                reply = handler(tx, request["key"], request["units"])
            finally:
                db.set_authorizer(None)
            if not db.in_transaction:
                raise ValueError("service changed transaction boundary")
            if packet["variant"] == "duplicate-event" and request["step"] == 2:
                tx.enqueue(request["key"])
            rollback = packet["variant"] == "rollback"
            db.execute("ROLLBACK" if rollback else "COMMIT")
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")
    print(json.dumps(dict(common, type="observe", reply=reply, visits=tx.visits,
                          barrier="rolled-back" if rollback else "committed")))
    print(json.dumps(dict(common, type="close", ok=True)))


if __name__ == "__main__":
    main()

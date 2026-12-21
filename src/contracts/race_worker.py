"""Two real reserve calls, one SQLite connection per call. Executed only in a child."""
from contextlib import closing
import json
from pathlib import Path
import runpy
import sqlite3
import sys
import threading
import time

# The isolated interpreter receives a fixed set of files, with no package on sys.path.
BASE = Path(__file__).parent
driver = runpy.run_path(str(BASE / "outbox_worker.py"))
read = runpy.run_path(str(BASE / "outbox_db.py"))["read"]


def before_lock(action, *_):
    # Keep query_only in force until the driver owns the write transaction.
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class Schedule:
    def __init__(self, plan, database, handler):
        self.plan = plan
        self.database = database
        self.handler = handler
        self.mutex = threading.RLock()
        self.position = 0
        self.barrier = None
        if plan["schedule"] == "overlap":
            self.barrier = threading.Barrier(2, action=self.release, timeout=3)

    def emit(self, phase, **fields):
        with self.mutex:
            self.position += 1
            event = dict(run=self.plan["run"], trace=self.plan["trace"], position=self.position, version=1,
                         phase=phase, **fields)
            print(json.dumps(event), flush=True)

    def release(self):
        self.emit("release", participants=self.plan["calls"])

    def invoke(self, call):
        try:
            if self.barrier and call["step"] == 2:
                time.sleep(self.plan["delay_ms"] / 1000)
            uri = self.database.as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=3)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA query_only=ON")
                db.set_authorizer(before_lock)
                tx = ScheduledTransaction(db, call, self)
                reply = self.handler(tx, call["key"], call["units"])
                if not tx.locked or not db.in_transaction:
                    raise ValueError("missing reservation lock")
                db.set_authorizer(None)
                # Record the snapshot before the next writer returns from exists().
                with self.mutex:
                    db.execute("COMMIT")
                    self.emit("commit", **call, reply=reply, visits=tx.visits,
                              snapshot=read(self.database, self.plan["deny_read"]))
            self.emit("close", **call)
        except Exception as error:
            if self.barrier:
                self.barrier.abort()
            self.emit("error", **call, reason=f"{type(error).__name__}: {error}")

    def execute(self):
        header = dict(version=1, run=self.plan["run"], trace=self.plan["trace"])
        print(json.dumps(dict(header, type="capabilities", observer="sqlite",
                              observations=["schedule", "reply", "staged", "inventory", "debits", "outbox"])),
              flush=True)
        print(json.dumps(dict(header, type="reset", snapshot=read(self.database))), flush=True)
        if not self.barrier:
            for call in self.plan["calls"]:
                self.invoke(call)
            return
        workers = [threading.Thread(target=self.invoke, args=(call,)) for call in self.plan["calls"]]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()


class ScheduledTransaction(driver["Transaction"]):
    def __init__(self, db, call, schedule):
        super().__init__(db, dict(call, run=schedule.plan["run"], trace=schedule.plan["trace"]),
                         BASE / "reserve.py")
        self.schedule = schedule
        self.call = call
        self.locked = False

    def exists(self, key):
        if key != self.call["key"] or self.locked:
            raise ValueError("expected one read of the request key")
        seen = super().exists(key)
        self.schedule.emit("read", **self.call, occupied=seen)
        if self.schedule.barrier:
            self.schedule.barrier.wait()
        self.db.set_authorizer(None)
        self.db.execute("PRAGMA query_only=OFF")
        self.db.execute("BEGIN IMMEDIATE")
        self.db.set_authorizer(driver["service_access"])
        self.locked = True
        current = super().exists(key)
        self.schedule.emit("locked", **self.call, occupied=current)
        return seen if self.schedule.plan["variant"] == "stale-read" else current


def main():
    packet = json.loads(sys.stdin.readline())
    plan, = packet["steps"]
    if plan["run"] != packet["run"] or plan["variant"] != packet["variant"]:
        raise ValueError("wrong schedule input")
    handler = runpy.run_path(str(BASE / "reserve.py"))["reserve"]
    Schedule(plan, Path(sys.argv[1]), handler).execute()


if __name__ == "__main__":
    main()

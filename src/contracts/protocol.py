"""Strict, ordered JSONL boundary. No command comes from comments or reports."""
import json
from dataclasses import dataclass
import os
import selectors
import signal
import subprocess
import tempfile
import time

from .predicate import MAX_INT
from .samples import prepare

OUTPUT_LIMIT = 4 * 1024 * 1024
TIMEOUT = 90


@dataclass(frozen=True)
class Adapter:
    """Prepared local image scoped to one clean pass."""
    language: str
    digest: str
    command: tuple
    timeout: float
    error: str | None = None


def decode(raw, *, report=False):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key {key!r}")
            obj[key] = value
        return obj

    def integer(text):
        n = int(text)
        # A saved static report can contain Go int64 endpoints. Keep the
        # portable wire protocol within the exact range of a JS number.
        if not (-(2**63) <= n < 2**63 if report else abs(n) <= MAX_INT):
            raise ValueError("unsafe JSON integer")
        return n

    def reject(text):
        raise ValueError(f"invalid numeric literal {text!r}")

    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_int=integer,
                      parse_float=reject, parse_constant=reject)
    if type(data) is not dict:
        raise ValueError("expected JSON object")
    return data


def execute(source, run, variant, traces, *, environment=None):
    inputs = b"".join(json.dumps(dict(run=run, trace=i, variant=variant, steps=steps)).encode()
                      + b"\n" for i, steps in enumerate(traces, 1))
    with tempfile.TemporaryDirectory(prefix="contracts-") as directory, tempfile.TemporaryFile() as stdin:
        timeout = TIMEOUT
        if isinstance(source, Adapter):
            if source.error:
                raise ValueError(source.error)
            command, env = source.command, {}
            timeout = source.timeout
        else:
            command, env = prepare(source, directory)
        if environment is not None:
            env = environment
        stdin.write(inputs)
        stdin.seek(0)
        data, diagnostics = bytearray(), bytearray()
        failure = None
        with subprocess.Popen(command, cwd=directory, env=env, stdin=stdin, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc, \
                selectors.DefaultSelector() as streams:
            streams.register(proc.stdout, selectors.EVENT_READ, ("stdout", data))
            streams.register(proc.stderr, selectors.EVENT_READ, ("stderr", diagnostics))
            deadline = time.monotonic() + timeout
            try:
                while streams.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    for key, _ in streams.select(remaining):
                        label, buffer = key.data
                        room = OUTPUT_LIMIT - len(buffer)
                        chunk = os.read(key.fd, min(65536, room + 1))
                        if not chunk:
                            streams.unregister(key.fileobj)
                        buffer.extend(chunk[:room])
                        if len(chunk) > room:
                            raise OverflowError(f"adapter output limit ({label})")
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            except (subprocess.TimeoutExpired, TimeoutError, OverflowError) as error:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                failure = str(error) if isinstance(error, OverflowError) else "adapter timeout"
            if proc.returncode and not failure:
                detail = diagnostics[:1024].decode(errors="replace").strip()
                failure = f"adapter exit {proc.returncode}: {detail}"
        return bytes(data), failure


def validate_packet(packet, kind, run, **expected):
    for key, expected_value in dict(type=kind, run=run, **expected).items():
        value = packet.get(key)
        if type(value) is not type(expected_value) or value != expected_value:
            raise ValueError(f"invalid {kind}.{key}")
    return packet


def observations(raw, run, language, traces):
    lines = iter(raw.split(b"\n"))

    def read(kind, **expected):
        line = next(lines, None)
        if not line:
            raise ValueError(f"missing {kind}")
        return validate_packet(decode(line), kind, run, **expected)

    read("capabilities", version=1, observer=language)
    for trace, steps in enumerate(traces, 1):
        read("reset", trace=trace, ok=True)
        for step, action in enumerate(steps, 1):
            packet = read("observe", trace=trace, step=step, call=f"{trace}:{step}", complete=True)
            yield trace, step, action, packet
    read("close", ok=True)
    if next(lines, None) != b"" or next(lines, None) is not None:
        raise ValueError("unexpected trailing data or missing final newline")

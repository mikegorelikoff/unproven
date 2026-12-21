"""Identify the input and local verifier for replay, without attesting either."""
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


def fingerprint(obj):
    return sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def native_dependency():
    """Resolve the same json-c installation as the isolated compiler invocation."""
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    try:
        return "".join(subprocess.check_output(["pkg-config", *options, "json-c"], timeout=5,
                                               env=env, stderr=subprocess.DEVNULL).decode()
                       for options in (("--modversion",), ("--cflags", "--libs")))
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        raise ValueError("runtime unavailable: pkg-config or json-c") from error


def build_environment(language, directory):
    env = dict(PATH=os.environ.get("PATH", os.defpath), HOME=str(directory), TMPDIR=str(directory))
    if language == "c_sharp":
        env.update(DOTNET_CLI_HOME=str(directory), DOTNET_CLI_TELEMETRY_OPTOUT="1",
                   DOTNET_NOLOGO="1", DOTNET_GENERATE_ASPNET_CERTIFICATE="false")
    if language == "go":
        env.update(GOPROXY="off", GOWORK="off", GOENV="off", GOTOOLCHAIN="local", CGO_ENABLED="0",
                   GOCACHE=os.environ.get("GOCACHE") or str(directory / "cache"))
    return env


def _build_release(language, executable):
    # The caller's SDK pins and environment do not apply to a private fixture build.
    with TemporaryDirectory(prefix="reserve-version-") as directory:
        folder = Path(directory).resolve() / language
        folder.mkdir()
        env = build_environment(language, folder)
        def version_of(*args):
            return subprocess.check_output(args, timeout=5, cwd=folder, env=env,
                                           stderr=subprocess.DEVNULL).decode().strip()
        release = version_of(executable, "version" if language == "go" else "--version")
        if language == "java":
            release += "\n" + version_of("javac", "-version")
        return release


def runtime_identity(language):
    executable = {"python": sys.executable, "go": "go", "typescript": "node",
                  "javascript": "node", "php": "php", "ruby": "ruby", "c": "cc",
                  "cpp": "c++", "java": "java", "c_sharp": "dotnet"}[language]
    try:
        path = Path(shutil.which(executable) or executable).resolve(strict=True)
        meta = path.stat()
        # A version manager can switch the toolchain behind an unchanged shim.
        if language in {"go", "java", "c_sharp"}:
            release = _build_release(language, executable)
        else:
            env = dict(os.environ)
            env.pop("NODE_OPTIONS", None)
            if language in {"c", "cpp"}:
                env = {"PATH": os.environ.get("PATH", os.defpath)}
            release = sys.version if language == "python" else subprocess.check_output(
                [executable, "--version"], timeout=5, env=env, stderr=subprocess.DEVNULL).decode().strip()
        if language in {"c", "cpp"}:
            release += native_dependency()
        return fingerprint([str(path), meta.st_size, meta.st_mtime_ns, release])
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unavailable"


def identity(source, **parameters):
    code = {p.name: sha256(p.read_bytes()).hexdigest()
            for p in Path(__file__).parent.glob("*.py")}
    if source.language in {"c", "cpp"}:
        header = Path(__file__).with_name("native_wire.h")
        code[header.name] = sha256(header.read_bytes()).hexdigest() if header.exists() else None
    versions = {name: version(name) for name in (
        "tree-sitter", "tree-sitter-" + source.language.replace("_", "-"), "z3-solver")}
    return fingerprint(dict(source=source.digest, language=source.language, code=code,
                            versions=versions, parameters=parameters))

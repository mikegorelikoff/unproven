"""Build trusted reserve fixtures in a private directory. No shell or project build files."""
from contextlib import contextmanager
from pathlib import Path
import shlex
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .checkpoints import instrument
from .evidence import build_environment, native_dependency
from .protocol import Adapter
from .source import FUNCTIONS, function_name, walk

GROUPS = {
    "base": ("python", "typescript"),
    "dynamic": ("javascript", "ruby", "php"),
    "managed": ("java", "c_sharp", "go"),
    "native": ("c", "cpp"),
}
GROUPS["all"] = tuple(lang for group in GROUPS.values() for lang in group)
TOOLS = {"javascript": "node", "ruby": "ruby", "php": "php", "java": "java",
         "c_sharp": "dotnet", "go": "go", "c": "cc", "cpp": "c++"}


def validate_entry(source):
    contract = source.single()
    if (contract.id, contract.function) != ("reserve/v1", "reserve"):
        raise ValueError(f"{source.path}: expected reserve/v1 on reserve")
    if source.language in {"java", "c_sharp"}:
        declarations = [node for node in walk(source.root) if node.type in FUNCTIONS
                        and function_name(node) == contract.function]
        if (declarations != [contract.node] or contract.node.type != "method_declaration"
                or contract.node.parent.parent.type != "class_declaration"):
            raise ValueError(f"{source.path}: expected one class method reserve")
    else:
        source.require_unique_entry(contract)


def _build(command, directory, env):
    proc = subprocess.run(command, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
    if proc.returncode:
        message = proc.stdout[:512].decode(errors="replace").strip()
        raise ValueError(f"adapter build failed ({command[0]}): {message}")
    return proc.stdout.decode().strip()


def _prepare(source, directory):
    lang = source.language
    tool = TOOLS[lang]
    if not shutil.which(tool):
        raise ValueError(f"runtime unavailable: {tool}")
    env = build_environment(lang, directory)
    filename = {"java": "Main.java", "c_sharp": "Program.cs", "javascript": "main.mjs"}.get(
        lang, "main" + source.path.suffix)
    path = directory / filename
    path.write_bytes(instrument(source))
    if lang in GROUPS["dynamic"]:
        return (tool, str(path))
    binary = directory / "reserve"
    if lang == "go":
        _build(["go", "build", "-o", str(binary), filename], directory, env)
    elif lang in GROUPS["native"]:
        shutil.copyfile(Path(__file__).with_name("native_wire.h"), directory / "native_wire.h")
        flags = _build(["pkg-config", "--cflags", "--libs", "json-c"], directory, env)
        standard = "-std=c11" if lang == "c" else "-std=c++17"
        _build([tool, standard, filename, "-o", str(binary), *shlex.split(flags)], directory, env)
    elif lang == "java":
        if not shutil.which("javac"):
            raise ValueError("runtime unavailable: javac")
        _build(["javac", "-encoding", "UTF-8", filename], directory, env)
        return ("java", "-cp", str(directory), "Main")
    elif lang == "c_sharp":
        (directory / "NuGet.Config").write_text(
            "<configuration><packageSources><clear/></packageSources></configuration>")
        (directory / "Reserve.csproj").write_text(
            '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>'
            '<TargetFramework>net8.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings>'
            '</PropertyGroup></Project>')
        _build(["dotnet", "build", "Reserve.csproj", "--disable-build-servers",
                "--configfile", "NuGet.Config", "-o", "out"], directory, env)
        return ("dotnet", str(directory / "out" / "Reserve.dll"))
    return (str(binary),)


@contextmanager
def adapters(sources, programs, timeout_ms=10000):
    """Reuse a compiled image within one pass only. Every invocation gets a new process."""
    with TemporaryDirectory(prefix="reserve-build-") as directory:
        bound = {}
        for lang, source in sources.items():
            if lang in GROUPS["base"]:
                bound[lang] = source
                continue
            folder = Path(directory) / lang
            folder.mkdir()
            try:
                if programs[lang]["runtime"] == "unavailable":
                    if lang in GROUPS["native"] and shutil.which(TOOLS[lang]):
                        native_dependency()
                    raise ValueError(f"runtime unavailable: {TOOLS[lang]}")
                command = _prepare(source, folder)
                bound[lang] = Adapter(lang, source.digest, command, timeout_ms / 1000)
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                reason = "adapter build timeout" if isinstance(error, subprocess.TimeoutExpired) else str(error)
                bound[lang] = Adapter(lang, source.digest, (), timeout_ms / 1000, reason)
        yield bound

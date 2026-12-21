"""Extract contracts only from real grammar comments. No project imports."""
from bisect import bisect_left
from dataclasses import dataclass, field
import hashlib
from importlib import import_module
from pathlib import Path
import re

from tree_sitter import Language, Node, Parser

from .predicate import Expr, Types, parse


LANGUAGES = {
    ".go": "go", ".py": "python", ".rb": "ruby", ".ts": "typescript",
    ".js": "javascript", ".c": "c", ".cpp": "cpp", ".cc": "cpp",
    ".cxx": "cpp", ".cs": "c_sharp", ".php": "php", ".java": "java",
}
FUNCTIONS = {
    "function_definition", "function_declaration", "method_declaration",
    "method_definition", "method", "singleton_method", "local_function_statement",
}
SCOPES = FUNCTIONS | {
    "lambda", "lambda_expression", "arrow_function", "function_expression",
    "func_literal", "anonymous_function", "anonymous_method_expression",
    "constructor_declaration", "block_expression", "generator_function_declaration",
    "generator_function", "do_block",
}
COMMENTS = {"comment", "line_comment", "block_comment"}
WRAPPERS = {"export_statement", "decorated_definition", "template_declaration"}
ID = r"[A-Za-z_][A-Za-z_0-9-]*"
HEADER = re.compile(r"@contract\s+([A-Za-z_][A-Za-z0-9_.-]*/v[1-9][0-9]*)")
CLAUSE = re.compile(rf"@(requires|ensures|assert|case)\s+({ID})"
                    rf"(?:\s*<-\s*({ID}(?:\s*,\s*{ID})*))?\s*:\s*(.+)")
MARKER = re.compile(r"@(contract|requires|ensures|assert|case)\b")


class MissingDependency(ValueError):
    """A parsed contract references a rule that was not provided."""


@dataclass
class Rule:
    kind: str
    name: str
    line: int
    text: str
    expr: Expr
    deps: tuple[str, ...]
    guard: Expr | None = None
    point: list | None = None

    @property
    def names(self):
        return self.expr.names | (self.guard.names if self.guard else set())


@dataclass
class Contract:
    id: str
    file: str
    function: str
    node: Node
    line: int
    rules: dict[str, Rule] = field(default_factory=dict)
    types: Types = field(default_factory=Types)

    def describe(self, rule):
        scope = _owner_path(self.node)
        return dict(id=f"{self.id}/{rule.name}", kind=rule.kind, file=self.file,
                    function=self.function, function_line=self.node.start_point.row + 1,
                    line=rule.line, predicate=rule.text,
                    **({"scope": scope} if scope else {}),
                    **({"point": rule.point} if rule.point is not None else {}),
                    dependencies=[f"{self.id}/{d}" for d in rule.deps])

    def summary(self):
        names = set().union(*(rule.names for rule in self.rules.values()))
        return dict(id=self.id, function=self.function, line=self.line,
                    function_line=self.node.start_point.row + 1,
                    rules=[self.describe(rule) for rule in self.rules.values()],
                    types={n: self.types.name_type(n).__name__ for n in sorted(names)})

    def add(self, line, text, point=None):
        match = CLAUSE.fullmatch(text)
        if not match:
            raise ValueError(f"{self.file}:{line}: malformed clause")
        kind, name, deps, body = match.groups()
        try:
            if (point is not None) != (kind == "assert"):
                raise ValueError("assert belongs inside, other clauses above the function")
            if name in self.rules:
                raise ValueError(f"duplicate rule {name}")
            links = tuple(d.strip() for d in deps.split(",")) if deps else ()
            if len(set(links)) != len(links):
                raise ValueError("duplicate dependency")
            guard = None
            value = body
            if kind == "case":
                if body.count("=>") != 1:
                    raise ValueError("expected guard => predicate")
                condition, value = body.split("=>")
                guard = parse(condition.strip())
                self.types.check(guard)
            expr = parse(value.strip())
            self.types.check(expr)
            self.rules[name] = Rule(kind, name, line, body, expr, links, guard, point)
        except ValueError as error:
            raise ValueError(f"{self.file}:{line}: {name}: {error}") from error

    def ancestors(self, name):
        seen = set()
        pending = list(self.rules[name].deps)
        while pending:
            dep = pending.pop()
            if dep not in seen:
                seen.add(dep)
                pending.extend(self.rules[dep].deps)
        return seen

    def order(self):
        if not self.rules:
            raise ValueError(f"{self.file}:{self.line}: empty contract")
        pending = self.rules.copy()
        result = []
        for rule in pending.values():
            missing = set(rule.deps) - self.rules.keys()
            if missing:
                raise MissingDependency(f"{self.file}:{rule.line}: missing dependencies {sorted(missing)}")
        while pending:
            ready = [r for r in pending.values() if not (pending.keys() & r.deps)]
            if not ready:
                line = next(iter(pending.values())).line
                raise ValueError(f"{self.file}:{line}: cycle involving {list(pending)}")
            for rule in ready:
                del pending[rule.name]
                result.append(rule)
        return result


@dataclass
class Source:
    path: Path
    data: bytes
    language: str
    root: Node
    contracts: list[Contract]

    @property
    def digest(self):
        return hashlib.sha256(self.data).hexdigest()

    def single(self):
        if len(self.contracts) != 1:
            raise ValueError(f"{self.path}: expected exactly one contract")
        return self.contracts[0]

    def require_unique_entry(self, contract):
        if self.language == "go":
            # Include bodyless declarations. A method and a free function
            # cannot share the same unqualified symbol in a diagnostic.
            declarations = [node for node in self.root.named_children
                            if node.type in {"function_declaration", "method_declaration"}
                            and node.child_by_field_name("name").text.decode() == contract.function]
        else:
            declarations = [node for node in walk(self.root) if node.type in FUNCTIONS
                            and function_name(node) == contract.function]
        if contract.node.parent != self.root or declarations != [contract.node]:
            lines = ", ".join(str(node.start_point.row + 1) for node in declarations)
            raise ValueError(f"{self.path}:{contract.node.start_point.row + 1}: "
                             f"expected one top-level {contract.function}, declarations at {lines}")

    def code_tokens(self):
        return [(node.type, sum(c.type not in COMMENTS for c in node.children),
                 node.text if not node.child_count else None)
                for node in walk(self.root) if node.type not in COMMENTS]

    def describe(self):
        return dict(file=str(self.path), language=self.language, sha256=self.digest,
                    contracts=[contract.summary() for contract in self.contracts])


def walk(root):
    todo = [root]
    while todo:
        node = todo.pop()
        yield node
        todo.extend(reversed(node.children))


def function_name(node):
    name = node.child_by_field_name("name")
    if name is None:
        # C and C++ nest the identifier inside one or more declarators.
        name = node.child_by_field_name("declarator")
        while name and name.child_by_field_name("declarator"):
            name = name.child_by_field_name("declarator")
    if not name or not node.child_by_field_name("body"):
        return None
    return name.text.decode()


def annotations(node):
    text = node.text.decode()
    if text.startswith("/*"):
        text = text[2:-2]
    else:
        text = text.removeprefix("//").removeprefix("#")
    for number, line in enumerate(text.split("\n"), node.start_point.row + 1):
        clause = line.strip().lstrip("*").strip()
        if MARKER.match(clause):
            yield number, clause


def _indent(data, node):
    prefix = data[data.rfind(b"\n", 0, node.start_byte) + 1:node.start_byte]
    leading = prefix[:len(prefix) - len(prefix.lstrip(b" \t\f"))]
    return len(leading.rsplit(b"\f", 1)[-1].expandtabs(8))


def _checkpoint_path(node, function):
    """Locate a comment between siblings without counting tokens inside prior statements."""
    path = []
    while node != function:
        parent = node.parent
        slot = sum(child.type not in COMMENTS and child.end_byte <= node.start_byte
                   for child in parent.children)
        path.append([parent.type, slot])
        node = parent
    return path[::-1]


def parse_source(path, *, data=None):
    path = Path(path)
    language = LANGUAGES.get(path.suffix.lower())
    if not language:
        raise ValueError(f"{path}: unsupported source extension")
    grammar = import_module("tree_sitter_" + language)
    entry = {"typescript": "language_typescript", "php": "language_php"}.get(language, "language")
    if data is None:
        data = path.read_bytes()
    data.decode("utf-8")
    root = Parser(Language(getattr(grammar, entry)())).parse(data).root_node
    comments, functions = [], []
    for node in walk(root):
        if node.is_error or node.is_missing:
            raise ValueError(f"{path}:{node.start_point.row + 1}: syntax error")
        if node.type in COMMENTS:
            comments.append(node)
        if node.type in FUNCTIONS:
            functions.append(node)

    markers = {n: list(annotations(n)) for n in comments}
    starts = [n.start_byte for n in comments]
    owners = {}
    seen = set()
    for function in functions:
        start = function
        while start.parent and start.parent.type in WRAPPERS:
            start = start.parent
        pos = start.start_byte
        index = bisect_left(starts, pos) - 1
        block = []
        while index >= 0:
            previous = comments[index]
            between = data[previous.end_byte:pos]
            if between.strip() or between.count(b"\n") > 1:
                break
            block.append(previous)
            pos = previous.start_byte
            index -= 1
        clauses = [(row, text) for n in reversed(block) for row, text in markers[n]]
        if not clauses:
            continue
        row, first = clauses[0]
        for node in block:
            line_start = data.rfind(b"\n", 0, node.start_byte) + 1
            if markers[node] and data[line_start:node.start_byte].strip():
                raise ValueError(f"{path}:{markers[node][0][0]}: trailing header annotation")
        header = HEADER.fullmatch(first)
        name = function_name(function)
        if not header or not name:
            raise ValueError(f"{path}:{row}: expected @contract operation/v1 before a named function")
        if header[1] in seen:
            raise ValueError(f"{path}:{row}: duplicate contract {header[1]}")
        seen.add(header[1])
        contract = Contract(header[1], str(path), name, function, row)
        owners[function] = contract
        for line, text in clauses[1:]:
            contract.add(line, text)
        for n in block:
            markers[n] = []

    for node, clauses in markers.items():
        if not clauses:
            continue
        parent = node.parent
        while parent and parent.type not in SCOPES:
            parent = parent.parent
        contract = owners.get(parent)
        body = parent.child_by_field_name("body") if parent else None
        # Python and Ruby attach leading body comments directly to the definition.
        in_body = body and body.start_byte <= node.start_byte < body.end_byte
        if (body and language in ("python", "ruby") and node.parent == parent
                and node.end_byte <= body.start_byte):
            header_end = max(child.end_point.row for child in parent.children
                             if child.type not in COMMENTS and child.end_byte <= body.start_byte)
            deeper = (_indent(data, node) > _indent(data, parent) if language == "python"
                      else node.start_point.column > parent.start_point.column)
            in_body = node.start_point.row > header_end and deeper
        if not contract or not in_body:
            raise ValueError(f"{path}:{clauses[0][0]}: orphan annotation")
        point = _checkpoint_path(node, parent)
        if language == "python":
            point = [point, _indent(data, node)]
        for line, text in clauses:
            contract.add(line, text, point)

    if not owners:
        raise ValueError(f"{path}:1: no contracts found")
    source = Source(path, data, language, root, list(owners.values()))
    for contract in source.contracts:
        if language == "go":
            source.require_unique_entry(contract)
        contract.order()
    return source


def _owner_path(node):
    names = []
    receiver = node.child_by_field_name("receiver")
    if receiver and receiver.type == "parameter_list":
        # Go binds the method to the receiver type, not the local parameter name.
        for param in receiver.named_children:
            kind = param.child_by_field_name("type")
            if kind:
                names.append(["receiver", [n.text.decode() for n in walk(kind)
                                           if not n.child_count and n.type not in COMMENTS]])
    node = node.parent
    while node:
        name = node.child_by_field_name("name")
        if name:
            names.append([node.type, name.text.decode()])
        node = node.parent
    return names[::-1]


def diff(old, new):
    def index(source):
        declarations = {}
        for node in walk(source.root):
            if node.type in FUNCTIONS:
                declarations.setdefault(function_name(node), []).append(node)
        result = {}
        for contract in source.contracts:
            scope = _owner_path(contract.node)
            matches = [node for node in declarations[contract.function] if _owner_path(node) == scope]
            if matches != [contract.node]:
                raise ValueError(f"{source.path}:{contract.line}: ambiguous function {contract.function}")
            for rule in contract.rules.values():
                item = contract.describe(rule)
                result[item["id"]] = contract, rule, item
        return result

    before, after = index(old), index(new)
    changed, relocated = {}, {}
    for key in sorted(before.keys() | after.keys()):
        snapshots = [table[key][2] if key in table else None
                     for table in (before, after)]
        if all(snapshots):
            fields = ("kind", "function", "scope", "predicate", "dependencies", "point")
            if all(snapshots[0].get(f) == snapshots[1].get(f) for f in fields):
                if snapshots[0]["line"] != snapshots[1]["line"]:
                    relocated[key] = dict(before=snapshots[0]["line"], after=snapshots[1]["line"])
                continue
        changed[key] = dict(before=snapshots[0], after=snapshots[1])
    affected = set(changed)
    for table in (before, after):
        for contract, rule, _ in table.values():
            dependencies = contract.ancestors(rule.name)
            if rule.kind == "ensures":
                dependencies.update(r.name for r in contract.rules.values() if r.kind == "requires")
            if any(f"{contract.id}/{d}" in changed for d in dependencies):
                affected.add(f"{contract.id}/{rule.name}")
    different = old.digest != new.digest or old.language != new.language
    return dict(status="changed" if different else "unchanged", changed_rules=changed,
                relocated=relocated, implementation_changed=(old.language != new.language
                                                              or old.code_tokens() != new.code_tokens()),
                dependents=sorted(affected - changed.keys()), source_changed=different,
                previous=old.digest, current=new.digest)

"""Independent A1/A1 oracle and a small, pre-commit Python transaction model."""
import ast

from .impact_graph import inspect_body
from .predicate import parse

RULES = {
    "scenario": ("requires", "req.Key == 1 && req.Units == 1"),
    "reply": ("ensures", "result.Reserved"),
    "debit": ("ensures", "state.Stock == 2 && state.Debits == 1 && state.Linked"),
    "REQ-1": ("case", "old.Units == 0 => effects.Count == 1 && effects.Linked"),
    "INV-1": ("case", "old.Units == 1 => effects.Count == 0 && effects.Unchanged"),
    "staged": ("assert", "point.Debits == 1 && point.Rows == 1"),
}


def check(name, facts=None, *, reason=None, cause=None):
    item = dict(id="reserve/v1/" + name, status="unknown")
    if reason:
        return dict(item, reason=reason)
    guard, _, predicate = RULES[name][1].rpartition("=>")
    if guard and not parse(guard.strip()).evaluate(facts):
        return dict(item, reason="unconfirmed event precondition")
    passed = parse(predicate.strip()).evaluate(facts)
    return dict(item, facts=facts, status="satisfied" if passed else "violated",
                **({"cause": cause or name} if not passed else {}))


def point_line(source):
    rule = source.single().rules.get("staged")
    lines = source.data.decode().split("\n")
    if rule and rule.kind == "assert" and rule.line < len(lines):
        marker, target = lines[rule.line - 1:rule.line + 1]
        if (marker.startswith("    #") and target.rstrip() == "    tx.checkpoint()"):
            return rule.line + 1
    return None


def rule_changes(source):
    rules = source.single().rules
    changes = set(rules) ^ set(RULES)
    for name in rules.keys() & RULES.keys():
        rule = rules[name]
        if (rule.kind, rule.text) != RULES[name] or rule.deps:
            changes.add(name)
    if point_line(source) is None:
        changes.add("staged")
    return sorted(changes)


def _same(statement, code):
    return ast.dump(statement) == ast.dump(ast.parse(code).body[0])


def _translate(source):
    module = ast.parse(source.data)
    if len(module.body) != 1 or not isinstance(module.body[0], ast.FunctionDef):
        raise ValueError("unsupported module or binding")
    function = module.body[0]
    body, function.body = function.body, [ast.Pass()]
    if not _same(function, "def reserve(tx, key, units): pass") or len(body) < 3:
        raise ValueError("unsupported signature or missing path")
    guard, *always, point, result = body
    if not (isinstance(guard, ast.If) and not guard.orelse and
            ast.dump(guard.test) == ast.dump(ast.parse("not tx.exists(key)", mode="eval").body)):
        raise ValueError("unsupported branch at line " + str(guard.lineno))
    if (not _same(point, "tx.checkpoint()") or point.lineno != point_line(source)
            or not _same(result, 'return "reserved"')):
        raise ValueError("unsupported checkpoint or return path")

    def writes(statements):
        for node in statements:
            if _same(node, "tx.debit(key, units)"):
                yield "debit"
            elif _same(node, "tx.enqueue(key)"):
                yield "enqueue"
            else:
                raise ValueError("unsupported operation at line " + str(node.lineno))

    return list(writes(guard.body)), list(writes(always))


def model(source, changed):
    info = inspect_body(source)
    base = dict(method="bounded-handler", symbol=info["symbol"], source=source.digest,
                operations=info["operations"], scope="pre-commit A1,A1",
                assumptions=["fresh stock 3, key A, integer units 1, serial successful calls",
                             "exists reads staged debits, debit subtracts units and inserts once",
                             "enqueue inserts one linked row per matching debit",
                             "checkpoint reads counts, no external writes, no failures or injection"])
    try:
        guarded, always = _translate(source)
        stock, debits, rows = 3, 0, 0
        paths = []
        for step in (1, 2):
            new = not debits
            actions = (guarded if new else []) + always
            for action in actions:
                if action == "debit":
                    if debits:
                        raise ValueError("multiple debit attempts outside successful-write model")
                    stock -= 1
                    debits += 1
                else:
                    rows += debits
            paths.append(dict(step=step, new_key=new, writes=actions, stock=stock,
                              debits=debits, rows=rows, reply="reserved"))
            if (stock, debits, rows) != (2, 1, 1):
                return dict(base, status="counterexample", paths=paths, prefix=["A1"] * step)
        if changed:
            raise ValueError("reference annotations changed")
        return dict(base, status="conditional", paths=paths)
    except (ValueError, SyntaxError, UnicodeError) as error:
        return dict(base, status="unknown", reason=str(error))

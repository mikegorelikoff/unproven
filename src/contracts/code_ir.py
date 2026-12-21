"""Static, path-local checks. Unsupported operations never become assumptions."""
import re

import z3

from .evidence import identity
from .predicate import EquivalenceUnknown
from .source import CLAUSE, COMMENTS, annotations, walk


class Unsupported(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Unsupported(reason)


def contents(node):
    return [child for child in node.named_children if child.type not in COMMENTS]


def only(node):
    children = contents(node)
    require(len(children) == 1, f"expected one child of {node.type}")
    return children[0]


def spelling(node):
    return node.text.decode()


def operation(node, op, *, through=None, **details):
    last = through or node
    return dict(op=op, line=node.start_point.row + 1, end_line=last.end_point.row + 1,
                bytes=[node.start_byte, last.end_byte],
                source=node.text[:last.end_byte - node.start_byte].decode(), **details)


def checkpoint(contract, rule):
    # Python and Ruby can attach a leading checkpoint to the function, outside its body node.
    for node in walk(contract.node):
        if node.type not in COMMENTS:
            continue
        for line, text in annotations(node):
            clause = CLAUSE.fullmatch(text)
            if line == rule.line and clause and clause.group(1, 2) == ("assert", rule.name):
                point = operation(node, "checkpoint", rule=rule.name)
                if point["line"] != point["end_line"]:
                    # Several clauses can share a block comment. Each occupies one line.
                    raw = text.encode()
                    offset = sum(len(part) + 1 for part in node.text.split(b"\n")[:line - point["line"]])
                    start = node.start_byte + node.text.index(raw, offset)
                    point.update(line=line, end_line=line, bytes=[start, start + len(raw)], source=text)
                return point
    raise Unsupported("missing checkpoint " + rule.name)


# Match only a complete signature from the grammar's function boundary to its body.
# This deliberately excludes defaults, overloaded types, async, generators etc.
NAME = r"[A-Za-z_][A-Za-z_0-9]*"
PARAM = rf"(?P<param>{NAME})"
STATIC_INT = rf"(?:(?:public|private|protected|static)\s+)*int\s+{NAME}\s*\(\s*int\s+{PARAM}\s*\)"
C_INT = rf"(?:static\s+)?int\s+{NAME}\s*\(\s*int\s+{PARAM}\s*\)"
SIGNATURE = {
    "go": rf"func\s+{NAME}\s*\(\s*{PARAM}\s+(?P<t>int64|int)\s*\)\s*(?P=t)",
    "python": rf"def\s+{NAME}\s*\(\s*{PARAM}\s*(?::\s*int\s*)?\)\s*(?:->\s*int\s*)?:",
    "ruby": rf"def\s+{NAME}\s*\(\s*{PARAM}\s*\)",
    "javascript": rf"function\s+{NAME}\s*\(\s*{PARAM}\s*\)",
    "typescript": rf"function\s+{NAME}\s*\(\s*{PARAM}\s*:\s*number\s*\)\s*:\s*number",
    "php": rf"function\s+{NAME}\s*\(\s*int\s+\${PARAM}\s*\)\s*:\s*int",
    "c": C_INT, "cpp": C_INT, "java": STATIC_INT, "c_sharp": STATIC_INT,
}
DECIMAL = r"(?:0|[1-9][0-9]{0,3})"


def integer_expr(node, reference, value, *, signed64=False):
    """Lower one AST expression with at most one addition or subtraction."""
    raw = spelling(node)
    if re.fullmatch(DECIMAL, raw):
        return z3.IntVal(int(raw))
    if raw == reference:
        return value
    require(node.type in ("binary_expression", "binary_operator", "binary"),
            f"unsupported expression {node.type}")
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    require(left and right and spelling(left) == reference and re.fullmatch(DECIMAL, spelling(right)),
            "expected integer parameter or field +/- small decimal")
    op = node.text[left.end_byte - node.start_byte:right.start_byte - node.start_byte].strip()
    require(op in (b"+", b"-"), "unsupported binary operator")
    result = value + (1 if op == b"+" else -1) * int(spelling(right))
    if signed64:
        result = (result + 2**63) % 2**64 - 2**63
    return result


def scalar_path(source, contract, match, nodes, report, solver):
    param = match["param"]
    require(param not in {"result", "true", "false", "_"}, "reserved parameter")
    x = z3.Int(param)
    profile = {
        "javascript": "Number, exact integral operands",
        "typescript": "number, exact integral operands",
        "java": "signed 32-bit int", "c_sharp": "signed 32-bit int",
        "ruby": "built-in Integer", "python": "built-in int",
        "php": "native int", "go": match.groupdict().get("t"),
        "c": "signed int, at least 16 bits", "cpp": "signed int, at least 16 bits",
    }[source.language]
    report.update(types={param: profile, "result": profile},
                  arithmetic="exact integer arithmetic, no overflow in this domain",
                  effects="no modeled effects, external calls excluded")
    # Even on a 16-bit C implementation, one +/- 9999 stays in range.
    solver.add(-10000 <= x, x <= 10000)
    reference = "$" + param if source.language == "php" else param
    report["domain"] = {param: [-10000, 10000]}
    for rule in contract.rules.values():
        if rule.kind == "assert":
            report["unresolved"] = checkpoint(contract, rule)
            raise Unsupported("inline checkpoints need a translated program point")
    if len(nodes) != 1 or nodes[0].type not in {"return", "return_statement"}:
        if nodes:
            extra = nodes[1] if nodes[0].type in {"return", "return_statement"} else nodes[0]
            report["unresolved"] = operation(extra, extra.type)
        raise Unsupported("expected a single direct return, no additional paths or statements")
    stmt = nodes[0]
    expr = only(stmt)
    if (source.language, expr.type) in {("go", "expression_list"), ("ruby", "argument_list")}:
        expr = only(expr)
    expression = operation(expr, "expression")
    try:
        result = integer_expr(expr, reference, x)
    except Unsupported:
        report["unresolved"] = expression
        raise
    report["ir"].append(operation(stmt, "return", expression=expression, binding={"result": str(result)}))
    return {param: x}, {}, {"result": result}


def go_fields(source, name):
    specs = [n for n in walk(source.root) if n.type == "type_spec"
             and spelling(n.child_by_field_name("name")) == name]
    require(len(specs) == 1, "expected unique local struct " + name)
    struct = specs[0].child_by_field_name("type")
    require(struct.type == "struct_type", "expected value struct")
    fields = {}
    for field in contents(only(struct)):
        children = contents(field)
        require(len(children) == 2 and children[0].type == "field_identifier"
                and spelling(children[1]) in {"string", "int64"}, "unsupported struct field")
        fields[spelling(children[0])] = spelling(children[1])
    return fields


def go_path(source, contract, nodes, report, solver):
    """Follow a by-value Go projection from an opaque call through a checkpoint."""
    func = contract.node
    params = func.child_by_field_name("parameters")
    target = func.child_by_field_name("result")
    require(params and target and target.type == "type_identifier", "expected Go value signature")
    arg = only(params)
    require(arg.type == "parameter_declaration" and len(contents(arg)) == 2
            and arg.child_by_field_name("name"), "expected one typed input")
    param = spelling(arg.child_by_field_name("name"))
    req_type = spelling(arg.child_by_field_name("type"))
    out_type = spelling(target)
    require(len(nodes) == 2 and nodes[0].type == "short_var_declaration"
            and nodes[1].type == "return_statement", "unsupported Go statements or branches")
    assign, ret = nodes
    local = only(assign.child_by_field_name("left"))
    call = only(assign.child_by_field_name("right"))
    require(local.type == "identifier" and call.type == "call_expression",
            "expected a direct call assigned to a value")
    callee = call.child_by_field_name("function")
    require(callee.type == "identifier" and spelling(only(call.child_by_field_name("arguments"))) == param,
            "unsupported call arguments")
    # Check the callee signature too. Its body and effects remain outside this path.
    definitions = [n for n in source.root.named_children if n.type == "function_declaration"
                   and spelling(n.child_by_field_name("name")) == spelling(callee)]
    require(len(definitions) == 1, "missing or ambiguous local callee")
    definition = definitions[0]
    inputs = only(definition.child_by_field_name("parameters"))
    output = definition.child_by_field_name("result")
    require(output and spelling(output) == out_type and inputs.type == "parameter_declaration"
            and len(contents(inputs)) <= 2 and spelling(inputs.child_by_field_name("type")) == req_type,
            "unsupported callee signature")
    fields = go_fields(source, out_type)
    require(len(fields) == 1, "expected a single returned field")
    field, dtype = next(iter(fields.items()))
    require(dtype == "int64" and go_fields(source, req_type).get(field) == dtype,
            "expected matching int64 fields")
    name = spelling(local)
    require(len({name, param, "result", "_"}) == 4, "ambiguous variable name")
    before, point, after = [f"{n}.{field}" for n in (param, name, "result")]
    x, y = z3.Ints(f"{before} {point}")
    report.update(types={key: "int64" for key in (before, point, after)},
                  arithmetic="Go signed int64 wraparound", effects="opaque call excluded")
    for key, symbol in [(before, x), (point, y)]:
        solver.add(-(2**63) <= symbol, symbol < 2**63)
        report["domain"][key] = [-(2**63), 2**63 - 1]
    report["trust"].append(f"{spelling(callee)} returns normally, result field unconstrained, effects excluded")
    report["ir"].append(operation(assign, "opaque-call", fresh=point))
    for rule in contract.rules.values():
        if rule.kind == "assert":
            require(assign.end_point.row + 1 < rule.line < ret.start_point.row + 1,
                    "checkpoint is outside the translated call-to-return path")
            report["ir"].append(checkpoint(contract, rule))
    expr = only(only(ret))
    if expr.type == "identifier" and spelling(expr) == name:
        result = y
    else:
        require(expr.type == "composite_literal" and spelling(expr.child_by_field_name("type")) == out_type,
                "unsupported Go return")
        pair = only(expr.child_by_field_name("body"))
        require(pair.type == "keyed_element" and spelling(pair.child_by_field_name("key")) == field,
                "expected the same field on return")
        result = integer_expr(only(pair.child_by_field_name("value")), point, y, signed64=True)
    report["ir"].append(operation(ret, "return", binding={after: str(result)}))
    return {before: x}, {point: y}, {after: result}


def lower(source, contract, report, solver):
    func = contract.node
    body = func.child_by_field_name("body")
    require(func.parent.type != "decorated_definition", "unsupported decorator")
    if source.language in {"c", "cpp", "c_sharp"}:
        require(not any(n.type.startswith("preproc") for n in walk(source.root))
                and b"\\\n" not in source.data, "unsupported preprocessing")
    if source.language == "java":
        require(b"\\u" not in source.data, "unsupported Unicode escape")
    nodes = contents(body)
    if source.language == "go" and len(nodes) == 1 and nodes[0].type == "statement_list":
        nodes = contents(nodes[0])
    last = next(child for child in reversed(func.children)
                if child.end_byte <= body.start_byte and child.type not in COMMENTS)
    entry = operation(func, "entry", through=last)
    entry["signature"] = entry["source"]
    match = re.fullmatch(SIGNATURE[source.language], entry["signature"])
    report["ir"].append(entry)
    if match:
        return scalar_path(source, contract, match, nodes, report, solver)
    require(source.language == "go", "unsupported signature")
    return go_path(source, contract, nodes, report, solver)


def check_code(source, goal):
    contract = source.single()
    if goal not in contract.rules:
        raise ValueError(f"unknown goal {goal!r}")
    rule = contract.rules[goal]
    report = dict(method="code-ir", scope="conditional normal return", language=source.language,
                  fingerprint=identity(source, method="code-ir", goal=goal),
                  source_sha256=source.digest, goal=contract.describe(rule), paths=[], ir=[],
                  domain={}, assumptions=[], obligations=[],
                  trust=["well-typed source as parsed, standard integer operators and types"])
    solver = z3.Solver()
    solver.set(timeout=3000)
    try:
        if rule.kind == "assert":
            report["unresolved"] = checkpoint(contract, rule)
        require(rule.kind == "ensures", "only postconditions on normal return are supported")
        inputs, points, results = lower(source, contract, report, solver)
        report["paths"] = ["entry -> return"]
        values = inputs | points | results
        require(all(contract.types.name_type(key) is int for key in values), "incompatible fact types")
        dependencies = contract.ancestors(goal)
        obligations = []
        for current in contract.order():
            if current.kind != "requires" and current.name not in dependencies | {goal}:
                continue
            if current.kind in {"requires", "assert"}:
                require(not any(current.expr.same_predicate(contract.rules[name].expr, contract.types)
                                for name in dependencies | {goal}
                                if contract.rules[name].kind == "ensures"),
                        f"assumption {current.name} repeats a goal")
                allowed = inputs if current.kind == "requires" else inputs | points
                require(not current.deps and current.expr.names <= allowed.keys(),
                        f"unavailable or dependent assumption {current.name}")
                report["assumptions"].append(contract.describe(current))
                solver.add(current.expr.evaluate(allowed, True))
            else:
                require(current.kind == "ensures" and current.expr.names <= values.keys(),
                        f"{current.name} needs facts outside this path")
                obligations.append(current)
        check = solver.check()
        require(check == z3.sat, "inconsistent or undecidable path assumptions")
        # Never assume a postcondition, even a declared prerequisite. Discharge
        # each independently against the actual return expression.
        for current in obligations:
            solver.push()
            solver.add(z3.Not(current.expr.evaluate(values, True)))
            check = solver.check()
            if check == z3.sat:
                model = solver.model()
                # Prefer a small example when it also falsifies the obligation.
                solver.add(*(z3.And(-10 <= v, v <= 10) for v in values.values()))
                if solver.check() == z3.sat:
                    model = solver.model()
                witness = {k: model.eval(v, model_completion=True).as_long() for k, v in values.items()}
                return dict(report, status="counterexample", failed=contract.describe(current), witness=witness)
            require(check == z3.unsat, solver.reason_unknown())
            solver.pop()
            report["obligations"].append(contract.describe(current))
        return dict(report, status="conditional")
    except (Unsupported, EquivalenceUnknown) as error:
        if "unresolved" not in report:
            report["unresolved"] = operation(contract.node.child_by_field_name("body"), "body")
        return dict(report, status="unknown", reason=str(error))

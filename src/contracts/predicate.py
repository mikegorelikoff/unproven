"""One typed syntax tree for sample checks and formula-only Z3 queries."""
from dataclasses import dataclass
import operator
import re

import z3

MAX_INT = 2**53 - 1
NAME = r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*"
TOKEN = re.compile(rf"\s*({NAME}|[0-9]+|&&|\|\||==|!=|<=|>=|[()<>!+\-])")
PRECEDENCE = {"||": 1, "&&": 2, "==": 3, "!=": 3, "<": 4, ">": 4,
              "<=": 4, ">=": 4, "+": 5, "-": 5}
OPS = {"==": operator.eq, "!=": operator.ne, ">": operator.gt,
       "<": operator.lt, ">=": operator.ge, "<=": operator.le,
       "+": operator.add, "-": operator.sub, "neg": operator.neg,
       "!": operator.not_, "&&": operator.and_, "||": operator.or_}
LOGIC = {"!": z3.Not, "&&": z3.And, "||": z3.Or}


class EquivalenceUnknown(Exception):
    """The solver could not rule out a restated goal."""


@dataclass(frozen=True)
class Expr:
    token: str
    args: tuple["Expr", ...] = ()

    def same_predicate(self, other, types):
        if self == other:
            return True
        # Use free symbols, even for result fields. Substituting a translated
        # return here would turn a legitimate checkpoint into the goal itself.
        symbols = types.symbols(self.names | other.names)
        solver = z3.Solver()
        solver.set(timeout=3000)
        solver.add(self.evaluate(symbols, True) != other.evaluate(symbols, True))
        check = solver.check()
        if check == z3.unknown:
            raise EquivalenceUnknown("predicate equivalence: " + solver.reason_unknown())
        return check == z3.unsat

    @property
    def names(self):
        if self.args:
            return set().union(*(arg.names for arg in self.args))
        return set() if self.literal is not None else {self.token}

    @property
    def literal(self):
        if self.token.isdigit():
            return int(self.token)
        return {"true": True, "false": False}.get(self.token)

    def evaluate(self, values, symbolic=False):
        if not self.args:
            value = self.literal
            if value is None:
                return values[self.token]
            if symbolic:
                return z3.BoolVal(value) if type(value) is bool else z3.IntVal(value)
            return value
        op = LOGIC.get(self.token, OPS[self.token]) if symbolic else OPS[self.token]
        return op(*(a.evaluate(values, symbolic) for a in self.args))


def parse(text):
    tokens = []
    pos = 0
    while pos < len(text):
        match = TOKEN.match(text, pos)
        if not match or len(tokens) >= 128:
            raise ValueError(f"invalid or oversized predicate at offset {pos}")
        tokens.append(match[1])
        pos = match.end()
    tokens.append("")
    cursor = 0

    def expression(minimum=1):
        nonlocal cursor
        token = tokens[cursor]
        cursor += 1
        if token in ("!", "-"):
            left = Expr("neg" if token == "-" else "!", (expression(6),))
        elif token == "(":
            left = expression()
            if tokens[cursor] != ")":
                raise ValueError("unclosed parenthesis")
            cursor += 1
        elif token.isdigit():
            if len(token) > 16 or int(token) > MAX_INT or str(int(token)) != token:
                raise ValueError("invalid integer")
            left = Expr(token)
        elif re.fullmatch(NAME, token):
            left = Expr(token)
        else:
            raise ValueError("expected a name, literal or expression")
        while PRECEDENCE.get(tokens[cursor], 0) >= minimum:
            op = tokens[cursor]
            cursor += 1
            right = expression(PRECEDENCE[op] + 1)
            left = Expr(op, (left, right))
        return left

    result = expression()
    if tokens[cursor]:
        raise ValueError(f"unexpected token {tokens[cursor]!r}")
    return result


class Types:
    """Unify equal operands across a contract. Unconstrained equality defaults to int."""

    def __init__(self):
        self.parents = {}

    def root(self, term):
        while term in self.parents:
            term = self.parents[term]
        return term

    def unify(self, a, b):
        a, b = self.root(a), self.root(b)
        if a == b:
            return
        if isinstance(a, type):
            a, b = b, a
        if isinstance(a, type):
            raise ValueError("predicate mixes bool and int")
        self.parents[a] = b

    def infer(self, expr):
        if not expr.args:
            return expr.token if expr.literal is None else type(expr.literal)
        args = [self.infer(arg) for arg in expr.args]
        if expr.token in ("==", "!="):
            self.unify(*args)
        else:
            for term in args:
                self.unify(term, bool if expr.token in LOGIC else int)
        return int if expr.token in ("+", "-", "neg") else bool

    def check(self, expr):
        self.unify(self.infer(expr), bool)

    def name_type(self, name):
        return bool if self.root(name) is bool else int

    def symbols(self, names):
        return {n: (z3.Bool if self.name_type(n) is bool else z3.Int)(n)
                for n in sorted(names)}


def prove(contract, goal, assumptions=None):
    """No code execution. A witness falsifies implication, not the application."""
    if goal not in contract.rules:
        raise ValueError(f"unknown goal {goal!r}")
    rule = contract.rules[goal]
    chosen = list(rule.deps) if assumptions is None else assumptions
    if len(set(chosen)) != len(chosen) or goal in chosen:
        raise ValueError("duplicate or circular assumptions")
    premises = []
    justifications = set(chosen)
    for name in chosen:
        if name not in contract.rules:
            raise ValueError(f"unknown assumption {name!r}")
        parents = contract.ancestors(name)
        if goal in parents:
            raise ValueError("circular assumption")
        justifications.update(parents)
        premises.append(contract.rules[name])
    if any(r.guard for r in [*premises, rule]):
        raise ValueError("case partition is checked only on samples")
    names = set().union(*(r.expr.names for r in [*premises, rule]))
    symbols = contract.types.symbols(names)
    report = dict(method="implication", scope="formulas", goal=contract.describe(rule),
                  assumptions=[contract.describe(p) for p in premises],
                  missing_dependencies=sorted(set(rule.deps) - set(chosen)))
    solver = z3.Solver()
    solver.set(timeout=3000)
    solver.add(*(p.expr.evaluate(symbols, True) for p in premises))
    check = solver.check()
    if check == z3.unsat:
        return dict(report, status="invalid", reason="inconsistent premises")
    if check == z3.sat:
        try:
            # Inspect the full justification graph for a hidden copy, but
            # assert only the selected premises when proving the implication.
            if any(contract.rules[name].expr.same_predicate(rule.expr, contract.types)
                   for name in sorted(justifications)):
                status = "unknown" if report["missing_dependencies"] else "invalid"
                return dict(report, status=status, reason="assumption repeats the goal")
        except EquivalenceUnknown as error:
            return dict(report, status="unknown", reason=str(error))
        solver.add(z3.Not(rule.expr.evaluate(symbols, True)))
        check = solver.check()
        if check == z3.unsat:
            if report["missing_dependencies"]:
                return dict(report, status="unknown", reason="missing dependencies")
            return dict(report, status="implied")
        if check == z3.sat:
            model = solver.model()
            values = {n: model.eval(v, model_completion=True) for n, v in symbols.items()}
            return dict(report, status="counterexample", witness={
                n: z3.is_true(v) if z3.is_bool(v) else v.as_long() for n, v in values.items()
            })
    return dict(report, status="unknown", reason=solver.reason_unknown())

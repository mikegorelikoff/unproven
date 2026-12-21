"""Input revisions and reverse reachability for the local reserve review."""
from collections import defaultdict, deque
from graphlib import TopologicalSorter
from hashlib import sha256
from pathlib import Path

from .code_ir import operation
from .evidence import fingerprint
from .source import COMMENTS


def module_digest(*names):
    return fingerprint({name: sha256(Path(__file__).with_name(name + ".py").read_bytes()).hexdigest()
                        for name in names})


def inspect_body(source):
    """Describe syntax paths. These are not proofs of the meaning of the operations."""
    contract = source.single()
    body = contract.node.child_by_field_name("body")
    branches = {"if_statement", "elif_clause", "conditional_expression", "ternary_expression"}
    actions = {"assignment", "augmented_assignment", "return_statement", "call", "call_expression",
               "assignment_expression", "augmented_assignment_expression", "throw_statement", "raise_statement"}
    operations, pending = [], [(body, [])]
    while pending:
        node, path = pending.pop()
        if node.type in actions:
            operations.append(operation(node, node.type, path=path))
        condition = node.child_by_field_name("condition") if node.type in branches else None
        if condition:
            operations.append(operation(condition, "branch", path=path))
        for child in reversed(node.named_children):
            arm = path
            if condition and child != condition and child.type not in COMMENTS:
                arm = [*path, dict(line=condition.start_point.row + 1,
                                   condition=condition.text.decode(),
                                   taken=child == node.child_by_field_name("consequence"))]
            pending.append((child, arm))
    return dict(status="unknown", reason="reserve control flow has no complete static translation",
                method="syntax-inventory", symbol=contract.function, source=source.digest,
                language=source.language, operations=operations)


def rule_inputs(source):
    """Keep local clause identities stable across versions. Bind the version separately."""
    return {rule.name: dict(language=source.language, function=source.single().function,
                            kind=rule.kind, predicate=rule.text, dependencies=list(rule.deps),
                            point=rule.point)
            for rule in source.single().order()}


def dependencies(contract, examples, program):
    graph = {}
    common = [r.name for r in contract.rules.values() if r.kind in ("requires", "ensures")]
    guards = ["rule:" + r.name for r in contract.rules.values() if r.guard]
    for rule in contract.order():
        refs = ["rule:" + rule.name, "interpreter"]
        if rule.guard:
            refs.append("requirement:" + rule.name)
        refs.extend("clause:" + dep for dep in rule.deps)
        graph["clause:" + rule.name] = refs
    graph["model"] = ["contract", "profile", "table", "links", "corpus", "reference", "requirements",
                      *("clause:" + name for name in contract.rules)]
    graph["code"] = ["artifact", "implementation", "translator", "operation-model",
                     "assumptions", "profile", "contract", "program-rules"]
    # Program goals and specification clauses can have identical names.
    # They are distinct consumers and never discharge one another.
    preconditions = {rule.name for rule in program.rules.values() if rule.kind == "requires"}
    for rule in program.order():
        parents = set(rule.deps)
        if rule.kind in ("ensures", "case", "assert"):
            parents.update(preconditions)
        name = "goal:" + rule.name
        graph[name] = ["annotation:" + rule.name, "implementation", "program_contract", "contract", "interpreter",
                       "translator", "assumptions", "profile", *("goal:" + dep for dep in parents)]
        graph["code"].append(name)
    graph["execution"] = ["artifact", "adapter", "observer", "environment", "assumptions",
                          "corpus", "implementation", "profile", "contract"]
    for case, rows in examples.items():
        applicable = {row["rule"].split("/")[-1] for row in rows if row.get("rule")}
        graph["expected:" + case] = ["contract", "profile", "interpreter", "corpus", *guards,
                                     *("clause:" + name for name in sorted(set(common) | applicable))]
        graph["sample:" + case] = ["execution", "expected:" + case, "table", "policy", "links"]
    graph["review"] = ["model", "code", "policy", "plan", "inventory", "execution", "verifier",
                       *("sample:" + name for name in examples)]
    TopologicalSorter(graph).prepare()  # Includes implicit precondition edges.
    return {name: sorted(set(refs)) for name, refs in graph.items()}


def changes(before, after):
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def affected(before, after):
    """Walk both graphs to retain the consumers of deleted dependencies."""
    inputs = changes(before["inputs"], after["inputs"])
    old, new = before["dependencies"], after["dependencies"]
    roots = inputs + changes(old, new)
    reverse = defaultdict(set)
    for graph in (old, new):
        for result, dependencies in graph.items():
            for dependency in dependencies:
                reverse[dependency].add(result)
    # A shortest explanation per changed input, even if another input is closer.
    paths = defaultdict(list)
    for root in roots:
        queue, seen = deque([[root]]), {root}
        while queue:
            path = queue.popleft()
            if path[-1] in old:
                paths[path[-1]].append(path)
            for record in sorted(reverse[path[-1]] - seen):
                seen.add(record)
                queue.append([*path, record])
    return dict(changed_inputs=inputs, changed_dependencies=changes(old, new),
                stale={record: dict(status="stale", paths=p) for record, p in paths.items()},
                independent_local_only=sorted(old.keys() - paths.keys()))

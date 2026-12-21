"""The additional reserve fixtures expose the stock at the named entry checkpoint."""
from .runtime import check_step
from .source import COMMENTS, walk

# These are fixed observer statements, never source text from a rule or report.
# C and C++ record __LINE__ - 1 in their shared observer instead.
OBSERVERS = {
    "javascript": ';(state.points["LINE"] ??= []).push({"point.Stock": state.stock});',
    "ruby": '(state[:points]["LINE"] ||= []) << {"point.Stock" => state[:stock]}',
    "php": "$state['points']['LINE'][] = ['point.Stock' => $state['stock']];",
    "go": 's.points["LINE"] = append(s.points["LINE"], object{"point.Stock": s.stock})',
    "java": 'state.points.computeIfAbsent("LINE", location -> new ArrayList<>())'
            '.add(Map.of("point.Stock", state.stock));',
    "c_sharp": 'state.Points.TryAdd("LINE", new()); '
               'state.Points["LINE"].Add(new() { ["point.Stock"] = state.Stock });',
}


def binding(source):
    contract = source.single()
    points = [rule for rule in contract.rules.values() if rule.kind == "assert"]
    if len(points) != 1 or points[0].name != "available" or points[0].deps:
        return None
    return contract, points[0]


def instrument(source):
    point = binding(source)
    if point is None or source.language not in OBSERVERS:
        return source.data
    contract, rule = point
    # In a braceless branch an inserted statement can steal the original body
    # (or make the sample unconditional). Accept only explicit statement lists.
    blocks = {"javascript": "statement_block", "php": "compound_statement",
              "java": "block", "c_sharp": "block"}
    if source.language in blocks:
        nodes = [node for node in walk(contract.node)
                 if node.type in COMMENTS and node.start_point.row == rule.line - 1]
        if len(nodes) != 1 or nodes[0].parent.type != blocks[source.language]:
            raise ValueError(f"{source.path}:{rule.line}: checkpoint requires an explicit block")
    lines = source.data.split(b"\n")
    line = lines[rule.line - 1]
    if not line.lstrip().startswith((b"// @assert ", b"# @assert ")):
        raise ValueError(f"{source.path}:{rule.line}: expected standalone @assert")
    indent = line[:len(line) - len(line.lstrip())]
    lines[rule.line - 1] = indent + OBSERVERS[source.language].replace("LINE", str(rule.line)).encode()
    return b"\n".join(lines)


def summary(point, records):
    result = dict(id="reserve/v1/available", line=None, status="unknown", checked=0,
                  reason="missing or unsupported entry checkpoint")
    if point is None:
        return result
    contract, rule = point
    result.update(line=rule.line, predicate=rule.text)
    if rule.expr.names != {"point.Stock"}:
        return result
    for row in records:
        packet = row["observation"] or {}
        samples = packet.get("points")
        sample = samples.get(str(rule.line)) if isinstance(samples, dict) else None
        call = f"{row['trace']}:{row['step']}"
        if (not isinstance(sample, list) or len(sample) != 1 or not isinstance(sample[0], dict)
                or type(sample[0].get("point.Stock")) is not int or len(samples) != 1):
            result.update(reason=f"missing or invalid entry snapshot at {call}")
            return result
        observed = sample[0]["point.Stock"]
        if observed != row["expected"].get("before", {}).get("stock"):
            result.update(reason=f"unconfirmed stock at entry {call}")
            return result
        outcomes, _ = check_step(contract, [rule], {}, packet)
        status, reason = outcomes[rule.name]
        result["checked"] += 1
        if status != "satisfied":
            result.update(status=status, reason=f"{reason} at {call}")
            return result
    if records:
        result.update(status="satisfied", reason=None)
    return result

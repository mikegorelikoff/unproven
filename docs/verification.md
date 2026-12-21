# What did the check establish?

[Home](../README.md) · [Agent integration](agents.md) · [Test guide](../CONTRIBUTING.md)

Run these commands after the [quickstart](../README.md#quickstart). The CLI emits one JSON object per command. Use `uv run unproven --help` to explore the full interface. The package also installs the `contracts` alias.

## Follow one Go payment

The [payment example](../examples/payment/payment.go) stores synthetic integer amounts in memory. Look at the rule before the function and the checkpoint inside the body.

```go
// @ensures returned: result.Cents == paid.Cents
// @ensures receipt <- exact, returned: result.Cents == req.Cents
func Accept(req Request) Receipt {
    paid := captureOrReplay(req)
    // @assert exact: paid.Cents == req.Cents
    return paid
}
```

### 1. Does the conclusion follow from the premises?

```sh
uv run unproven prove examples/payment/payment.go --goal receipt --assume exact,returned
```

`implied` means that if the captured amount matches the request and the returned amount matches the capture, the returned amount matches the request. Both premises remain assumptions here.

### 2. What follows from the actual body?

```sh
uv run unproven check-code examples/payment/payment.go --goal returned
uv run unproven check-code examples/payment/payment.go --goal once
```

The first command reports `conditional` because `return paid` links the receipt to the local value on the translated path. Inspect the reported types, paths, operations and assumptions. The second exits 3 with `unknown`. A returned receipt alone cannot establish the number of charges.

### 3. What happened during execution?

Run executable checks only on local programs you have reviewed. The payment example requires Go.

```sh
uv run unproven verify examples/payment/payment.go
uv run unproven verify examples/payment/payment.go --variant duplicate-charge
```

The second command deliberately exits 1. It records a duplicate charge in the local gateway exercise. The evidence covers the executed traces. It says nothing about a live provider.

## Replay a duplicate event

The [reservation example](../examples/reserve/reserve.py) starts with three units. `A1` requests one unit under key A. A second identical request must leave stock unchanged and emit no extra event. The normal run covers 258 traces and 726 calls.

```sh
sample=examples/reserve/reserve.py
uv run unproven verify "$sample"
mkdir -p .unproven
run=$(mktemp -d .unproven/replay.XXXXXXXX)
uv run unproven verify "$sample" --variant duplicate-event > "$run/event.json" || test "$?" -eq 1
uv run unproven replay "$sample" "$run/event.json" --variant control
```

In the saved failure, `first_failure.id` is `reserve/v1/INV-1` and `first_failure.observation.delta` contains an extra `A`. Replaying against the control checks the recorded case with the normal implementation.

## Observe overlapping requests

```sh
work=$(mktemp -d)
uv run unproven race examples/outbox/reserve.py --store "$work/run" --delay-ms 80
```

Inspect the phase records, committed debit and linked SQLite outbox row for the two overlapping A1 calls. The sequential control exercises a retry. Only the recorded overlapping schedules support a claim about overlap. Missing observations leave the corresponding claim open. An outbox row does not establish downstream delivery.

## Inspect the model separately

```sh
uv run unproven graph examples/reserve/graph.json
```

This checks the supplied finite table over two keys and three quantities. The complete model has eight reachable states and 48 transitions. The graph command executes no application code. Runtime observations and the relationship between the table and an implementation need their own checks.

## Where to look next

- [Contract extraction](../src/contracts/source.py) binds named rules to real comment nodes and rejects dependency cycles.
- [Ten-language controls](../tests/code_matrix.py) include a body mutation, rule weakening and an unsupported branch.
- [The cancellation policy](../src/contracts/specs/story-cancel.md) is a training exercise.
- [The paired study](../examples/study/plan.json) uses scripted fixtures. It provides no estimate of real agent performance.

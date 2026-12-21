import { readFileSync } from 'node:fs'

type State = { stock: number, accepted: Map<string, number>, events: string[] }
type Profile = { integer: number, wide: string, optional?: string | null }
type Trace = { run: string, trace: number } & (
  { variant: 'profile/v1', steps: [Profile] } |
  { variant: 'control' | 'duplicate-event' | 'ignore-conflict' | 'missing-journal',
    steps: { key: string, units: number }[] }
)

// @contract reserve/v1
// @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0)
// @ensures other: new.Other == old.Other
// @case REQ-1: old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && effects.Count == 1 && effects.SameKey
// @case REQ-3: old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && effects.Count == 0
// @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
// @case REQ-2: old.Units != 0 && old.Units != req.Units => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
function reserve(state: State, key: string, units: number, variant: string): string {
  const prior = state.accepted.get(key)
  if (prior === undefined) {
    if (units > state.stock) return 'insufficient'
    state.accepted.set(key, units)
    state.stock -= units
    state.events.push(key)
  } else if (prior === units) {
    if (variant === 'duplicate-event') state.events.push(key)
  } else if (variant !== 'ignore-conflict') {
    return 'conflict'
  }
  return 'reserved'
}

function snapshot(prefix: string, state: State, key: string) {
  const other = key === 'A' ? 'B' : 'A'
  return {
    [prefix + '.Stock']: state.stock,
    [prefix + '.Units']: state.accepted.get(key) ?? 0,
    [prefix + '.Other']: state.accepted.get(other) ?? 0,
  }
}

function emit(data: object) {
  console.log(JSON.stringify(data))
}

function profile(value: Profile): Profile {
  const { integer, wide, optional } = value
  return { integer, wide, optional }
}

let run: string | undefined
for (const line of readFileSync(0, 'utf8').trimEnd().split('\n')) {
  const input: Trace = JSON.parse(line)
  const { variant, trace, steps } = input
  if (run === undefined) {
    run = input.run
    emit({ type: 'capabilities', run, version: 1, observer: 'typescript' })
  }
  const state: State = { stock: 3, accepted: new Map(), events: [] }
  emit({ type: 'reset', run, trace, ok: true })
  if (variant === 'profile/v1') {
    emit({ type: 'observe', run, trace, step: 1, call: trace + ':1',
      complete: true, value: profile(steps[0]) })
    continue
  }
  steps.forEach(({ key, units }, i) => {
    const prior = snapshot('old', state, key)
    const before = state.events.slice()
    const reply = reserve(state, key, units, variant)
    const facts = { ...prior, ...snapshot('new', state, key) }
    const intact = before.every((event, j) => event === state.events[j])
    const events = variant !== 'missing-journal' ? state.events.slice() : undefined
    const delta = variant !== 'missing-journal' && intact ? state.events.slice(before.length) : undefined
    emit({
      type: 'observe', run, trace, step: i + 1, call: trace + ':' + (i + 1),
      complete: true, facts, points: {}, reply, delta, events,
      events_before: variant === 'missing-journal' ? undefined : before,
    })
  })
}
emit({ type: 'close', run, ok: true })

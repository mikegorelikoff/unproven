import { readFileSync } from 'node:fs'

// @contract reserve/v1
// @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0)
// @ensures other: new.Other == old.Other
// @case REQ-1: old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && effects.Count == 1 && effects.SameKey
// @case REQ-3: old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && effects.Count == 0
// @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
// @case REQ-2: old.Units != 0 && old.Units != req.Units => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
function reserve(state, key, units, variant, dispatch) {
  // @assert available: point.Stock >= 0
  const prior = state.accepted.get(key)
  if (prior === undefined) {
    if (units > state.stock) return Promise.resolve('insufficient')
    state.accepted.set(key, units)
    state.stock -= units
    dispatch(key)
  } else if (prior === units) {
    if (variant === 'duplicate-event') dispatch(key)
  } else if (variant !== 'ignore-conflict') {
    return Promise.resolve('conflict')
  }
  return Promise.resolve('reserved')
}

function snapshot(prefix, state, key) {
  const other = key === 'A' ? 'B' : 'A'
  return {
    [prefix + '.Stock']: state.stock,
    [prefix + '.Units']: state.accepted.get(key) ?? 0,
    [prefix + '.Other']: state.accepted.get(other) ?? 0,
  }
}

async function invoke(state, events, variant, { key, units }) {
  const jobs = []
  let closed = false
  const send = value => events.push(value)
  function dispatch(value) {
    if (closed) throw new Error('sender registered after completion')
    jobs.push(new Promise(resolve => setImmediate(() => {
      send(value)
      resolve(true)
    })))
  }

  const prior = snapshot('old', state, key)
  const before = events.slice()
  state.points = {}
  const reply = await reserve(state, key, units, variant, dispatch)
  const atReturn = events.slice()
  // The iterator includes work registered while an earlier send is pending.
  let complete = true
  for (const job of jobs) {
    if (await job !== true) complete = false
  }
  closed = true
  if (variant === 'boundary/v1') {
    return { complete, value: { reply, at_return: atReturn, events: events.slice(), barrier: complete } }
  }

  const facts = { ...prior, ...snapshot('new', state, key) }
  const observation = { complete, facts, reply, points: state.points }
  if (variant !== 'missing-journal' && complete) {
    observation.events_before = before
    observation.events = events.slice()
    observation.delta = events.slice(before.length)
  }
  return observation
}

function emit(packet) {
  console.log(JSON.stringify(packet))
}

let run
for (const line of readFileSync(0, 'utf8').trimEnd().split('\n')) {
  const input = JSON.parse(line)
  const { variant, trace, steps } = input
  if (run === undefined) {
    run = input.run
    emit({ type: 'capabilities', run, version: 1, observer: 'javascript' })
  }
  const state = { stock: 3, accepted: new Map() }
  const events = []
  emit({ type: 'reset', run, trace, ok: true })
  for (const [i, action] of steps.entries()) {
    const step = i + 1
    const request = variant === 'boundary/v1' ? { key: 'A', units: 1 } : action
    const result = variant === 'profile/v1' ? { complete: true, value: action }
      : await invoke(state, events, variant, request)
    emit({ type: 'observe', run, trace, step, call: trace + ':' + step, ...result })
  }
}
emit({ type: 'close', run, ok: true })

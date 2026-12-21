require 'json'
require 'thread'

# @contract reserve/v1
# @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0)
# @ensures other: new.Other == old.Other
# @case REQ-1: old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && effects.Count == 1 && effects.SameKey
# @case REQ-3: old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && effects.Count == 0
# @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
# @case REQ-2: old.Units != 0 && old.Units != req.Units => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
def reserve(state, key, units, variant, dispatch)
  # @assert available: point.Stock >= 0
  prior = state[:accepted][key]
  if prior.nil?
    return 'insufficient' if units > state[:stock]

    state[:accepted][key] = units
    state[:stock] -= units
    dispatch.call(key)
  elsif prior == units
    dispatch.call(key) if variant == 'duplicate-event'
  elsif variant != 'ignore-conflict'
    return 'conflict'
  end
  'reserved'
end

def snapshot(prefix, state, key)
  other = key == 'A' ? 'B' : 'A'
  {
    "#{prefix}.Stock" => state[:stock],
    "#{prefix}.Units" => state[:accepted].fetch(key, 0),
    "#{prefix}.Other" => state[:accepted].fetch(other, 0)
  }
end

def invoke(state, events, variant, action)
  gate = Queue.new
  jobs = []
  lock = Mutex.new
  closed = false
  send_event = ->(value) { events << value }
  dispatch = lambda do |value|
    lock.synchronize do
      raise 'sender registered after completion' if closed
      jobs << Thread.new do
        gate.pop
        send_event.call(value)
        :sent
      end
    end
  end

  key = action.fetch('key')
  prior = snapshot('old', state, key)
  before = events.dup
  state[:points] = {}
  reply = reserve(state, key, action.fetch('units'), variant, dispatch)
  at_return = events.dup
  lock.synchronize { closed = true }
  jobs.each { gate << :release }
  complete = jobs.map(&:value).all? { |result| result == :sent }
  if variant == 'boundary/v1'
    return { complete: complete, value: { reply: reply, at_return: at_return,
                                          events: events.dup, barrier: complete } }
  end

  facts = prior.merge(snapshot('new', state, key))
  observation = { complete: complete, facts: facts, reply: reply, points: state[:points] }
  if variant != 'missing-journal' && complete
    observation.merge!(events_before: before, events: events.dup, delta: events.drop(before.size))
  end
  observation
end

run = nil
STDIN.each_line do |line|
  input = JSON.parse(line)
  variant, trace, steps = input.values_at('variant', 'trace', 'steps')
  unless run
    run = input.fetch('run')
    puts JSON.generate(type: 'capabilities', run: run, version: 1, observer: 'ruby')
  end
  state = { stock: 3, accepted: {} }
  events = []
  puts JSON.generate(type: 'reset', run: run, trace: trace, ok: true)
  steps.each.with_index(1) do |action, step|
    request = variant == 'boundary/v1' ? { 'key' => 'A', 'units' => 1 } : action
    result = if variant == 'profile/v1'
               { complete: true, value: action }
             else
               invoke(state, events, variant, request)
             end
    puts JSON.generate(type: 'observe', run: run, trace: trace, step: step, call: "#{trace}:#{step}", **result)
  end
end
puts JSON.generate(type: 'close', run: run, ok: true)

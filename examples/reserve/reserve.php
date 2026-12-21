<?php
declare(strict_types=1);

// @contract reserve/v1
// @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0)
// @ensures other: new.Other == old.Other
// @case REQ-1: old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && effects.Count == 1 && effects.SameKey
// @case REQ-3: old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && effects.Count == 0
// @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
// @case REQ-2: old.Units != 0 && old.Units != req.Units => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
function reserve(array &$state, string $key, int $units, string $variant, callable $dispatch): string
{
    // @assert available: point.Stock >= 0
    $prior = $state['accepted'][$key] ?? null;
    if ($prior === null) {
        if ($units > $state['stock']) {
            return 'insufficient';
        }
        $state['accepted'][$key] = $units;
        $state['stock'] -= $units;
        $dispatch($key);
    } elseif ($prior === $units) {
        if ($variant === 'duplicate-event') {
            $dispatch($key);
        }
    } elseif ($variant !== 'ignore-conflict') {
        return 'conflict';
    }
    return 'reserved';
}

function snapshot(string $prefix, array $state, string $key): array
{
    $other = $key === 'A' ? 'B' : 'A';
    return [
        "$prefix.Stock" => $state['stock'],
        "$prefix.Units" => $state['accepted'][$key] ?? 0,
        "$prefix.Other" => $state['accepted'][$other] ?? 0,
    ];
}

function sender(array &$events, array &$types): callable
{
    // Observe the actual argument before any parameter or array-key coercion.
    return function ($key) use (&$events, &$types): void {
        $types[] = gettype($key);
        $events[] = $key;
    };
}

function observeCalls(int $attempts): array
{
    $state = ['stock' => 3, 'accepted' => []];
    $events = $types = [];
    $dispatch = sender($events, $types);
    for ($i = 0; $i < $attempts; ++$i) {
        $state['points'] = [];
        reserve($state, 'A', 1, $i === 0 ? 'control' : 'duplicate-event', $dispatch);
    }
    return ['calls' => count($events), 'types' => $types, 'events' => $events];
}

function emit(array $packet): void
{
    echo json_encode($packet, JSON_THROW_ON_ERROR), "\n";
}

$run = null;
while (($line = fgets(STDIN)) !== false) {
    $input = json_decode($line, true, 512, JSON_THROW_ON_ERROR);
    $trace = $input['trace'];
    $variant = $input['variant'];
    if ($run === null) {
        $run = $input['run'];
        emit(['type' => 'capabilities', 'run' => $run, 'version' => 1, 'observer' => 'php']);
    }
    $state = ['stock' => 3, 'accepted' => []];
    $events = $types = [];
    $dispatch = sender($events, $types);
    emit(['type' => 'reset', 'run' => $run, 'trace' => $trace, 'ok' => true]);
    foreach ($input['steps'] as $index => $action) {
        $step = $index + 1;
        $packet = ['type' => 'observe', 'run' => $run, 'trace' => $trace,
                   'step' => $step, 'call' => "$trace:$step", 'complete' => true];
        if ($variant === 'profile/v1') {
            $packet['value'] = $action;
        } elseif ($variant === 'boundary/v1') {
            $packet['value'] = ['single' => observeCalls(1), 'repeated' => observeCalls(2)];
        } else {
            $key = $action['key'];
            $prior = snapshot('old', $state, $key);
            $before = $events;
            $state['points'] = [];
            $packet['reply'] = reserve($state, $key, $action['units'], $variant, $dispatch);
            $packet['facts'] = $prior + snapshot('new', $state, $key);
            $packet['points'] = (object) $state['points'];
            if ($variant !== 'missing-journal') {
                $packet['events_before'] = $before;
                $packet['events'] = $events;
                $packet['delta'] = array_slice($events, count($before));
            }
        }
        emit($packet);
    }
}
emit(['type' => 'close', 'run' => $run, 'ok' => true]);

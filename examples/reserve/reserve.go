// Trusted JSONL fixture. Each input record starts with an empty ledger.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
)

type state struct {
	stock    int
	accepted map[string]int
	events   []string
	points   map[string][]object
}

// @contract reserve/v1
// @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0)
// @ensures other: new.Other == old.Other
// @case REQ-1: old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && effects.Count == 1 && effects.SameKey
// @case REQ-3: old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && effects.Count == 0
// @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
// @case REQ-2: old.Units != 0 && old.Units != req.Units => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
func reserve(s *state, key string, units int, variant string) string {
	// @assert available: point.Stock >= 0
	if held, ok := s.accepted[key]; ok {
		if held != units && variant != "ignore-conflict" {
			return "conflict"
		}
		if held == units && variant == "duplicate-event" {
			s.events = append(s.events, key)
		}
	} else {
		if units > s.stock {
			return "insufficient"
		}
		s.stock -= units
		s.accepted[key] = units
		s.events = append(s.events, key)
	}
	return "reserved"
}

type object map[string]any

func (s *state) snapshot(facts object, prefix, key string) {
	other := "B"
	if key == "B" {
		other = "A"
	}
	facts[prefix+".Stock"] = s.stock
	facts[prefix+".Units"] = s.accepted[key]
	facts[prefix+".Other"] = s.accepted[other]
}

func boundary() object {
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	cancelled := false
	events := []string{}
	go func() {
		defer close(done)
		<-ctx.Done()
		cancelled = ctx.Err() == context.Canceled
		events = append(events, "A")
	}()
	cancel()
	// Only the worker's close publishes its writes to the observer.
	_, open := <-done
	return object{"cancelled_before_write": cancelled, "events": events, "completed": !open}
}

func main() {
	input, output := json.NewDecoder(os.Stdin), json.NewEncoder(os.Stdout)
	input.UseNumber()
	emit := func(packet object) {
		if err := output.Encode(packet); err != nil {
			panic(err)
		}
	}
	var run string
	for {
		var trace struct {
			Run, Variant string
			Trace        int
			Steps        []object
		}
		if err := input.Decode(&trace); err == io.EOF {
			break
		} else if err != nil {
			panic(err)
		}
		if run == "" {
			run = trace.Run
			emit(object{"type": "capabilities", "run": run, "version": 1, "observer": "go"})
		}
		s := state{stock: 3, accepted: map[string]int{}, events: []string{}}
		emit(object{"type": "reset", "run": run, "trace": trace.Trace, "ok": true})
		for i, action := range trace.Steps {
			packet := object{"type": "observe", "run": run, "trace": trace.Trace, "step": i + 1,
				"call": fmt.Sprintf("%d:%d", trace.Trace, i+1), "complete": true}
			switch trace.Variant {
			case "profile/v1":
				integer, err := action["integer"].(json.Number).Int64()
				if err != nil {
					panic(err)
				}
				value := object{"integer": integer, "wide": action["wide"].(string)}
				if optional, ok := action["optional"]; ok {
					value["optional"] = optional
				}
				packet["value"] = value
			case "boundary/v1":
				packet["value"] = boundary()
			default:
				key := action["key"].(string)
				units, err := action["units"].(json.Number).Int64()
				if err != nil {
					panic(err)
				}
				facts := object{}
				s.snapshot(facts, "old", key)
				before := append([]string{}, s.events...)
				s.points = map[string][]object{}
				packet["reply"] = reserve(&s, key, int(units), trace.Variant)
				s.snapshot(facts, "new", key)
				packet["facts"], packet["points"] = facts, s.points
				if trace.Variant != "missing-journal" {
					packet["events_before"], packet["events"] = before, s.events
					if len(s.events) >= len(before) {
						packet["delta"] = s.events[len(before):]
					}
				}
			}
			emit(packet)
		}
	}
	emit(object{"type": "close", "run": run, "ok": true})
}

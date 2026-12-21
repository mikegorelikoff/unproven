// A synchronous, in-memory demo. There is no payment provider or network.
package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"slices"
)

type Request struct {
	Key   string
	Cents int64
}

type Receipt struct {
	Cents int64
}

var ledger map[string]Receipt
var gateway []int64
var variant string

func captureOrReplay(req Request) Receipt {
	paid, found := ledger[req.Key]
	if !found || variant == "duplicate-charge" {
		gateway = append(gateway, req.Cents)
	}
	if !found {
		paid = Receipt{Cents: req.Cents}
		if variant == "wrong-amount" {
			paid.Cents++
		}
		ledger[req.Key] = paid
	}
	return paid
}

// @contract payment.accept/v1
// @requires positive: req.Cents > 0
// @ensures initial: !first || !old.Paid
// @ensures charged: old.Paid || (effects.Charges == 1 && effects.Amount == req.Cents)
// @ensures once: !old.Paid || effects.Charges == 0
// @ensures recorded: new.Paid
// @ensures returned: result.Cents == paid.Cents
// @ensures receipt <- exact, returned: result.Cents == req.Cents
func Accept(req Request) Receipt {
	paid := captureOrReplay(req)
	// @assert exact: paid.Cents == req.Cents
	return paid
}

type packet = map[string]any

// The verifier inserts calls only into a temporary copy at actual assertion lines.
var points map[int][]packet

func observePoint(line int, req Request, paid Receipt) {
	points[line] = append(points[line], packet{"paid.Cents": paid.Cents, "req.Cents": req.Cents})
}

type input struct {
	Run     string
	Trace   int
	Variant string
	Steps   []Request
}

func main() {
	in := bufio.NewScanner(os.Stdin)
	out := json.NewEncoder(os.Stdout)
	var run string
	for in.Scan() {
		var trace input
		if err := json.Unmarshal(in.Bytes(), &trace); err != nil {
			panic(err)
		}
		if run == "" {
			run = trace.Run
			out.Encode(packet{"type": "capabilities", "version": 1, "run": run, "observer": "go"})
		}
		ledger, gateway, variant = make(map[string]Receipt), nil, trace.Variant
		out.Encode(packet{"type": "reset", "run": run, "trace": trace.Trace, "ok": true})
		for index, req := range trace.Steps {
			_, before := ledger[req.Key]
			prefix := slices.Clone(gateway)
			points = make(map[int][]packet)
			result := Accept(req)
			_, after := ledger[req.Key]
			step := index + 1
			record := packet{
				"type": "observe", "run": run, "trace": trace.Trace, "step": step,
				"call": fmt.Sprintf("%d:%d", trace.Trace, step), "complete": true,
				"facts":  packet{"old.Paid": before, "new.Paid": after, "result.Cents": result.Cents},
				"points": points,
			}
			if variant != "missing-journal" && len(gateway) >= len(prefix) && slices.Equal(prefix, gateway[:len(prefix)]) {
				record["delta"] = append([]int64{}, gateway[len(prefix):]...)
			}
			out.Encode(record)
		}
	}
	if err := in.Err(); err != nil {
		panic(err)
	}
	out.Encode(packet{"type": "close", "run": run, "ok": true})
}

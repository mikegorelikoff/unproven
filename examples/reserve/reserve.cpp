#include "native_wire.h"
#include <exception>
#include <stdexcept>
#include <string_view>

// @contract reserve/v1
// @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0)
// @ensures other: new.Other == old.Other
// @case REQ-1: old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && effects.Count == 1 && effects.SameKey
// @case REQ-3: old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && effects.Count == 0
// @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
// @case REQ-2: old.Units != 0 && old.Units != req.Units => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
static const char *reserve(State *state, int key, int units, const char *variant) {
    // @assert available: point.Stock >= 0
    observe_stock(state, __LINE__ - 1);
    const std::string_view mode(variant);
    int &held = state->accepted[key];
    if (held) {
        if (held != units) return mode == "ignore-conflict" ? "reserved" : "conflict";
        if (mode == "duplicate-event") dispatch(state->events, key);
        return "reserved";
    }
    if (state->stock < units) return "insufficient";
    state->stock -= units;
    held = units;
    dispatch(state->events, key);
    return "reserved";
}

struct Sender {
    json_object *events;
    json_object *origins;

    void send(const char *origin) noexcept {
        dispatch(events, 0);
        append(origins, json_object_new_string(origin));
    }
};

struct OnExit {
    Sender &sender;

    ~OnExit() {
        sender.send(std::uncaught_exceptions() ? "unwind" : "normal");
    }
};

static json_object *boundary() {
    json_object *result = json_object_new_object();
    Sender sender{json_object_new_array(), json_object_new_array()};
    try {
        OnExit guard{sender};
        sender.send("body");
        throw std::runtime_error("dispatch failed");
    } catch (const std::runtime_error &error) {
        add(result, "exception", json_object_new_string(error.what()));
    }
    add(result, "events", sender.events);
    add(result, "origins", sender.origins);
    return result;
}

int main() {
    return run_adapter("cpp", reserve, boundary);
}

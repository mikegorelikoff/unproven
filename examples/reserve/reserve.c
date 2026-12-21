#include "native_wire.h"
#include <stdbool.h>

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
    if (state->accepted[key] != 0) {
        if (state->accepted[key] != units)
            return strcmp(variant, "ignore-conflict") == 0 ? "reserved" : "conflict";
        if (strcmp(variant, "duplicate-event") == 0) dispatch(state->events, key);
    } else {
        if (units > state->stock) return "insufficient";
        state->stock -= units;
        state->accepted[key] = units;
        dispatch(state->events, key);
    }
    return "reserved";
}

/* One instrumented byte. Only the owner releases the allocation. */
typedef struct {
    volatile unsigned char *data;
    size_t capacity;
    int reads;
    json_object *writes;
    json_object *releases;
} Buffer;

static unsigned char load_byte(Buffer *buffer) {
    ++buffer->reads;
    return buffer->data[0];
}

static void store_byte(Buffer *buffer, unsigned char byte) {
    buffer->data[0] = byte;
    append(buffer->writes, json_object_new_int(load_byte(buffer)));
}

static void release(Buffer *buffer, const char *actor) {
    if (!buffer->data) exit(3);
    free((void *)buffer->data);
    buffer->data = NULL;
    append(buffer->releases, json_object_new_string(actor));
}

static bool touch(Buffer *buffer, size_t length) {
    if (length == 0 || length > buffer->capacity) return false;
    unsigned char before = load_byte(buffer);
    store_byte(buffer, before + 1);
    store_byte(buffer, before);
    return true;
}

static json_object *boundary(void) {
    Buffer buffer = {malloc(1), 1, 0, json_object_new_array(), json_object_new_array()};
    if (!buffer.data) exit(3);
    buffer.data[0] = 65;
    json_object *result = json_object_new_object();
    add(result, "rejected", json_object_new_boolean(!touch(&buffer, buffer.capacity + 1)));
    if (!buffer.data) exit(3);
    add(result, "reads_on_reject", json_object_new_int(buffer.reads));
    add(result, "writes_on_reject", buffer.writes);
    buffer.writes = json_object_new_array();
    add(result, "before", json_object_new_int(buffer.data[0]));
    add(result, "accepted", json_object_new_boolean(touch(&buffer, buffer.capacity)));
    if (!buffer.data) exit(3);
    add(result, "after", json_object_new_int(buffer.data[0]));
    add(result, "writes", buffer.writes);
    release(&buffer, "owner");
    add(result, "releases", buffer.releases);
    return result;
}

int main(void) {
    return run_adapter("c", reserve, boundary);
}

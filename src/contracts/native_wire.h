#ifndef CONTRACTS_NATIVE_WIRE_H
#define CONTRACTS_NATIVE_WIRE_H

/* Private JSONL driver for the trusted reserve/v1 fixtures. The parent checks
 * the value profile before starting the process and supplies canonical input. */
#define _POSIX_C_SOURCE 200809L
#include <json_object.h>
#include <json_tokener.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef __cplusplus
#include <exception>
#endif

typedef struct {
    int stock;
    int accepted[2];
    json_object *events;
    json_object *points;
} State;

typedef const char *(*Operation)(State *, int, int, const char *);

static void add(json_object *obj, const char *name, json_object *value) {
    if (json_object_object_add(obj, name, value) != 0) exit(2);
}

static void append(json_object *array, json_object *value) {
    if (json_object_array_add(array, value) != 0) exit(2);
}

static json_object *field(json_object *obj, const char *name) {
    json_object *value;
    if (!json_object_object_get_ex(obj, name, &value) || !value) exit(2);
    return value;
}

static void dispatch(json_object *journal, int key) {
    if (journal) append(journal, json_object_new_string(key == 0 ? "A" : "B"));
}

static void observe_stock(State *state, int line) {
    char location[24];
    snprintf(location, sizeof(location), "%d", line);
    json_object *visits;
    if (!json_object_object_get_ex(state->points, location, &visits)) {
        visits = json_object_new_array();
        add(state->points, location, visits);
    }
    json_object *sample = json_object_new_object();
    add(sample, "point.Stock", json_object_new_int(state->stock));
    append(visits, sample);
}

static json_object *packet(const char *type, json_object *run, int trace) {
    json_object *obj = json_object_new_object();
    add(obj, "type", json_object_new_string(type));
    add(obj, "run", json_object_get(run));
    if (trace) add(obj, "trace", json_object_new_int(trace));
    return obj;
}

static void emit(json_object *obj) {
    /* A later process failure must not discard an already observed step. */
    if (puts(json_object_to_json_string_ext(obj, JSON_C_TO_STRING_PLAIN)) == EOF || fflush(stdout) == EOF) exit(2);
    json_object_put(obj);
}

static json_object *profile(json_object *action) {
    json_object *result = json_object_new_object();
    int64_t integer = json_object_get_int64(field(action, "integer"));
    add(result, "integer", json_object_new_int64(integer));
    add(result, "wide", json_object_get(field(action, "wide")));
    json_object *optional;
    if (json_object_object_get_ex(action, "optional", &optional))
        add(result, "optional", json_object_get(optional));
    return result;
}

/* Snapshot the sequence now. Event keys are immutable. */
static json_object *slice(json_object *journal, size_t start) {
    json_object *keys = json_object_new_array();
    for (size_t i = start; i < json_object_array_length(journal); ++i)
        append(keys, json_object_get(json_object_array_get_idx(journal, i)));
    return keys;
}

static void invoke(Operation operation, State *state, json_object *action,
                   const char *variant, json_object *observation) {
    const char *name = json_object_get_string(field(action, "key"));
    int key = strcmp(name, "A") == 0 ? 0 : 1;
    int units = json_object_get_int(field(action, "units"));
    json_object *facts = json_object_new_object();
    add(facts, "old.Stock", json_object_new_int(state->stock));
    add(facts, "old.Units", json_object_new_int(state->accepted[key]));
    add(facts, "old.Other", json_object_new_int(state->accepted[1 - key]));
    state->points = json_object_new_object();
    add(observation, "points", state->points);
    size_t before = state->events ? json_object_array_length(state->events) : 0;
    if (state->events) add(observation, "events_before", slice(state->events, 0));

#ifdef __cplusplus
    try {
#endif
        const char *reply = operation(state, key, units, variant);
        add(observation, "reply", json_object_new_string(reply));
#ifdef __cplusplus
    } catch (const std::exception &error) {
        add(observation, "exception", json_object_new_string(error.what()));
    } catch (...) {
        add(observation, "exception", json_object_new_string("unknown C++ exception"));
    }
#endif

    add(facts, "new.Stock", json_object_new_int(state->stock));
    add(facts, "new.Units", json_object_new_int(state->accepted[key]));
    add(facts, "new.Other", json_object_new_int(state->accepted[1 - key]));
    add(observation, "facts", facts);
    if (state->events) {
        add(observation, "events", slice(state->events, 0));
        add(observation, "delta", slice(state->events, before));
    }
}

static int run_adapter(const char *observer, Operation operation, json_object *(*boundary)(void)) {
    char *line = NULL;
    size_t capacity = 0;
    json_object *run = NULL;
    while (getline(&line, &capacity, stdin) >= 0) {
        json_object *input = json_tokener_parse(line);
        if (!input) exit(2);
        if (!run) {
            run = json_object_get(field(input, "run"));
            json_object *hello = packet("capabilities", run, 0);
            add(hello, "version", json_object_new_int(1));
            add(hello, "observer", json_object_new_string(observer));
            emit(hello);
        }
        int trace = json_object_get_int(field(input, "trace"));
        const char *variant = json_object_get_string(field(input, "variant"));
        json_object *steps = field(input, "steps");
        State state = {3, {0, 0}, NULL, NULL};
        if (strcmp(variant, "missing-journal") != 0) {
            state.events = json_object_new_array();
            if (!state.events) exit(2);
        }
        json_object *reset = packet("reset", run, trace);
        add(reset, "ok", json_object_new_boolean(1));
        emit(reset);
        for (size_t i = 0; i < json_object_array_length(steps); ++i) {
            json_object *action = json_object_array_get_idx(steps, i);
            json_object *result = packet("observe", run, trace);
            char call[48];
            snprintf(call, sizeof(call), "%d:%zu", trace, i + 1);
            add(result, "call", json_object_new_string(call));
            add(result, "step", json_object_new_int64(i + 1));
            if (strcmp(variant, "profile/v1") == 0)
                add(result, "value", profile(action));
            else if (strcmp(variant, "boundary/v1") == 0)
                add(result, "value", boundary());
            else
                invoke(operation, &state, action, variant, result);
            add(result, "complete", json_object_new_boolean(1));
            emit(result);
        }
        json_object_put(state.events);
        json_object_put(input);
    }
    free(line);
    if (!run || !feof(stdin)) return 2;
    json_object *done = packet("close", run, 0);
    add(done, "ok", json_object_new_boolean(1));
    emit(done);
    json_object_put(run);
    return 0;
}

#endif

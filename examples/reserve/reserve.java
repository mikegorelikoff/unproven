// Trusted JSONL fixture for Java 17. Only JDK classes are used.
import java.io.*;
import java.util.*;
import java.util.concurrent.*;
import static java.nio.charset.StandardCharsets.UTF_8;

public class Main {
    private static final class State {
        int stock = 3;
        final Map<String, Integer> accepted = new HashMap<>();
        final List<String> events = new ArrayList<>();
        Map<String, List<Map<String, Integer>>> points;

        void snapshot(Map<String, Integer> facts, String prefix, String key) {
            facts.put(prefix + ".Stock", stock);
            facts.put(prefix + ".Units", accepted.getOrDefault(key, 0));
            facts.put(prefix + ".Other", accepted.getOrDefault(key.equals("A") ? "B" : "A", 0));
        }
    }

    // @contract reserve/v1
    // @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0)
    // @ensures other: new.Other == old.Other
    // @case REQ-1: old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && effects.Count == 1 && effects.SameKey
    // @case REQ-3: old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && effects.Count == 0
    // @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
    // @case REQ-2: old.Units != 0 && old.Units != req.Units => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
    static String reserve(State state, String key, int units, String variant) {
        // @assert available: point.Stock >= 0
        Integer held = state.accepted.get(key);
        if (held != null) {
            if (held != units)
                return variant.equals("ignore-conflict") ? "reserved" : "conflict";
            if (variant.equals("duplicate-event"))
                state.events.add(key);
        } else {
            if (units > state.stock)
                return "insufficient";
            state.stock -= units;
            state.accepted.put(key, units);
            state.events.add(key);
        }
        return "reserved";
    }

    private static CompletionStage<Void> start(CompletableFuture<Void> gate) {
        return gate.thenRunAsync(() -> { throw new IllegalStateException("late failure"); });
    }

    private static Map<String, Object> boundary() {
        var gate = new CompletableFuture<Void>();
        var work = start(gate).toCompletableFuture();
        var result = new LinkedHashMap<String, Object>();
        result.put("pending_at_return", !work.isDone());
        gate.complete(null);
        try {
            work.join();
        } catch (CompletionException failure) {
            Throwable error = failure.getCause();
            result.put("error", error.getClass().getSimpleName());
            result.put("message", error.getMessage());
        }
        result.put("completed", work.isDone());
        return result;
    }

    private static Map<String, Object> profile(Map<?, ?> action) {
        var value = new LinkedHashMap<String, Object>();
        value.put("integer", (Long) action.get("integer"));
        value.put("wide", (String) action.get("wide"));
        if (action.containsKey("optional"))
            value.put("optional", (String) action.get("optional"));
        return value;
    }

    private static void observe(State state, Map<?, ?> action, String variant, Map<String, Object> packet) {
        String key = (String) action.get("key");
        int units = Math.toIntExact((Long) action.get("units"));
        var facts = new HashMap<String, Integer>();
        state.snapshot(facts, "old", key);
        var before = List.copyOf(state.events);
        state.points = new HashMap<>();
        packet.put("reply", reserve(state, key, units, variant));
        state.snapshot(facts, "new", key);
        packet.put("facts", facts);
        packet.put("points", state.points);
        if (!variant.equals("missing-journal")) {
            packet.put("events_before", before);
            packet.put("events", state.events);
            if (state.events.size() >= before.size())
                packet.put("delta", state.events.subList(before.size(), state.events.size()));
        }
    }

    public static void main(String[] args) throws IOException {
        var reader = new BufferedReader(new InputStreamReader(System.in, UTF_8));
        var out = new PrintWriter(System.out, true, UTF_8);
        String run = null;
        for (String line; (line = reader.readLine()) != null; ) {
            var input = new Wire(line).read();
            if (run == null) {
                run = (String) input.get("run");
                out.println(json(Map.of("type", "capabilities", "run", run, "version", 1, "observer", "java")));
            }
            long trace = (Long) input.get("trace");
            String variant = (String) input.get("variant");
            var state = new State();
            out.println(json(Map.of("type", "reset", "run", run, "trace", trace, "ok", true)));
            int step = 0;
            for (Object item : (List<?>) input.get("steps")) {
                var action = (Map<?, ?>) item;
                ++step;
                var packet = new LinkedHashMap<String, Object>(Map.of(
                    "type", "observe", "run", run, "trace", trace,
                    "step", step, "call", trace + ":" + step, "complete", true));
                switch (variant) {
                    case "profile/v1" -> packet.put("value", profile(action));
                    case "boundary/v1" -> packet.put("value", boundary());
                    default -> observe(state, action, variant, packet);
                }
                out.println(json(packet));
            }
        }
        out.println(json(Map.of("type", "close", "run", run, "ok", true)));
    }

    // The host validates input before invoking us. Its wire subset has only
    // objects, arrays of actions, decimal integers, text and optional null.
    private static final class Wire {
        private final String line;
        private int pos;
        Wire(String line) { this.line = line; }

        private boolean take(char ch) {
            while (pos < line.length() && Character.isWhitespace(line.charAt(pos))) ++pos;
            if (pos == line.length() || line.charAt(pos) != ch) return false;
            ++pos;
            return true;
        }

        private void expect(char ch) {
            if (!take(ch)) throw new IllegalArgumentException("Expected " + ch);
        }

        private String string() {
            expect('"');
            var text = new StringBuilder();
            while (true) {
                char ch = line.charAt(pos++);
                if (ch == '"') return text.toString();
                if (ch == '\\') {
                    char escape = line.charAt(pos++);
                    if (escape == 'u') {
                        ch = (char) Integer.parseInt(line, pos, pos + 4, 16);
                        pos += 4;
                    } else {
                        int index = "\"\\/bfnrt".indexOf(escape);
                        ch = "\"\\/\b\f\n\r\t".charAt(index);
                    }
                }
                text.append(ch);
            }
        }

        private Object value() {
            if (take('[')) {
                var actions = new ArrayList<Map<String, Object>>();
                if (!take(']')) {
                    do { actions.add(object()); } while (take(','));
                    expect(']');
                }
                return actions;
            }
            if (line.charAt(pos) == '"') return string();
            if (line.startsWith("null", pos)) {
                pos += 4;
                return null;
            }
            int start = pos;
            take('-');
            while (pos < line.length() && Character.isDigit(line.charAt(pos))) ++pos;
            return Long.parseLong(line, start, pos, 10);
        }

        private Map<String, Object> object() {
            expect('{');
            var result = new LinkedHashMap<String, Object>();
            if (!take('}')) {
                do {
                    String key = string();
                    if (result.containsKey(key)) throw new IllegalArgumentException("Duplicate key");
                    expect(':');
                    result.put(key, value());
                } while (take(','));
                expect('}');
            }
            return result;
        }

        Map<String, Object> read() {
            var result = object();
            if (!line.substring(pos).isBlank()) throw new IllegalArgumentException("Trailing data");
            return result;
        }
    }

    private static String json(Object value) {
        if (value instanceof Map<?, ?> map) {
            var result = new StringJoiner(",", "{", "}");
            map.forEach((key, item) -> result.add(json(key) + ":" + json(item)));
            return result.toString();
        }
        if (value instanceof List<?> list) {
            var result = new StringJoiner(",", "[", "]");
            for (Object item : list) result.add(json(item));
            return result.toString();
        }
        if (value instanceof String text) {
            var result = new StringBuilder("\"");
            for (char ch : text.toCharArray()) {
                if (ch == '"' || ch == '\\') result.append('\\').append(ch);
                else if (ch < 32) result.append(String.format("\\u%04x", (int) ch));
                else result.append(ch);
            }
            return result.append('"').toString();
        }
        return String.valueOf(value);
    }
}

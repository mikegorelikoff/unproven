// Trusted JSONL fixture for .NET 8.
using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

internal static class Program
{
    private sealed class State
    {
        public int Stock = 3;
        public readonly Dictionary<string, int> Accepted = new();
        public readonly List<string> Events = new();
        public Dictionary<string, List<Dictionary<string, int>>> Points;

        public void Snapshot(Dictionary<string, int> facts, string prefix, string key)
        {
            facts[prefix + ".Stock"] = Stock;
            facts[prefix + ".Units"] = Accepted.GetValueOrDefault(key);
            facts[prefix + ".Other"] = Accepted.GetValueOrDefault(key == "A" ? "B" : "A");
        }
    }

    // @contract reserve/v1
    // @requires initial: !first || (old.Stock == 3 && old.Units == 0 && old.Other == 0)
    // @ensures other: new.Other == old.Other
    // @case REQ-1: old.Units == 0 && old.Stock >= req.Units => result.Reply == 1 && new.Stock == old.Stock - req.Units && new.Units == req.Units && effects.Count == 1 && effects.SameKey
    // @case REQ-3: old.Units == 0 && old.Stock < req.Units => result.Reply == 3 && new.Stock == old.Stock && new.Units == 0 && effects.Count == 0
    // @case INV-1: old.Units == req.Units => result.Reply == 1 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
    // @case REQ-2: old.Units != 0 && old.Units != req.Units => result.Reply == 2 && new.Stock == old.Stock && new.Units == old.Units && effects.Count == 0
    private static string reserve(State state, string key, int units, string variant)
    {
        // @assert available: point.Stock >= 0
        if (state.Accepted.TryGetValue(key, out int held))
        {
            if (held != units)
                return variant == "ignore-conflict" ? "reserved" : "conflict";
            if (variant == "duplicate-event")
                state.Events.Add(key);
        }
        else
        {
            if (units > state.Stock)
                return "insufficient";
            state.Stock -= units;
            state.Accepted.Add(key, units);
            state.Events.Add(key);
        }
        return "reserved";
    }

    private static async Task<object> Boundary()
    {
        using var source = new CancellationTokenSource();
        Task work = Task.Delay(Timeout.Infinite, source.Token);
        string phase = work.Status.ToString();
        source.Cancel();
        bool sameToken = false;
        try
        {
            await work;
        }
        catch (OperationCanceledException error)
        {
            sameToken = error.CancellationToken == source.Token;
        }
        return new { phase_at_request = phase, completed = work.IsCompleted,
                     terminal = work.Status.ToString(), same_token = sameToken };
    }

    private static object Profile(JsonElement action)
    {
        var value = new Dictionary<string, object>
        {
            ["integer"] = action.GetProperty("integer").GetInt64(),
            ["wide"] = action.GetProperty("wide").GetString()
        };
        if (action.TryGetProperty("optional", out var optional))
            value["optional"] = optional.GetString();
        return value;
    }

    private static void Emit(object packet) => Console.WriteLine(JsonSerializer.Serialize(packet));

    public static async Task Main()
    {
        string run = null;
        while (Console.ReadLine() is string line)
        {
            using var document = JsonDocument.Parse(line);
            var input = document.RootElement;
            if (run == null)
            {
                run = input.GetProperty("run").GetString();
                Emit(new { type = "capabilities", run, version = 1, observer = "c_sharp" });
            }
            int trace = input.GetProperty("trace").GetInt32();
            string variant = input.GetProperty("variant").GetString();
            var state = new State();
            Emit(new { type = "reset", run, trace, ok = true });
            int step = 0;
            foreach (var action in input.GetProperty("steps").EnumerateArray())
            {
                ++step;
                var packet = new Dictionary<string, object>
                {
                    ["type"] = "observe", ["run"] = run, ["trace"] = trace,
                    ["step"] = step, ["call"] = $"{trace}:{step}", ["complete"] = true
                };
                if (variant == "profile/v1")
                    packet["value"] = Profile(action);
                else if (variant == "boundary/v1")
                    packet["value"] = await Boundary();
                else
                {
                    string key = action.GetProperty("key").GetString();
                    int units = action.GetProperty("units").GetInt32();
                    var facts = new Dictionary<string, int>();
                    state.Snapshot(facts, "old", key);
                    var before = state.Events.ToArray();
                    state.Points = new();
                    packet["reply"] = reserve(state, key, units, variant);
                    state.Snapshot(facts, "new", key);
                    packet["facts"] = facts;
                    packet["points"] = state.Points;
                    if (variant != "missing-journal")
                    {
                        packet["events_before"] = before;
                        packet["events"] = state.Events;
                        if (state.Events.Count >= before.Length)
                            packet["delta"] = state.Events.GetRange(before.Length, state.Events.Count - before.Length);
                    }
                }
                Emit(packet);
            }
        }
        Emit(new { type = "close", run, ok = true });
    }
}

"""Independent expectations for the reserve/v1 sender probes."""


def expected():
    return {
        "javascript": {"reply": "reserved", "at_return": [], "events": ["A"], "barrier": True},
        "ruby": {"reply": "reserved", "at_return": [], "events": ["A"], "barrier": True},
        "php": {
            "single": {"calls": 1, "types": ["string"], "events": ["A"]},
            "repeated": {"calls": 2, "types": ["string", "string"], "events": ["A", "A"]},
        },
    }

"""Independent expectations for the two native boundary probes."""


def expected():
    return {
        "c": {
            "rejected": True, "reads_on_reject": 0, "writes_on_reject": [], "accepted": True,
            "before": 65, "writes": [66, 65], "after": 65, "releases": ["owner"],
        },
        "cpp": {
            "exception": "dispatch failed", "events": ["A", "A"], "origins": ["body", "unwind"],
        },
    }

"""Observations required in addition to the synchronous reserve corpus."""


def expected():
    return {
        "java": {"pending_at_return": True, "completed": True,
                 "error": "IllegalStateException", "message": "late failure"},
        "c_sharp": {"phase_at_request": "WaitingForActivation", "completed": True,
                    "terminal": "Canceled", "same_token": True},
        "go": {"cancelled_before_write": True, "events": ["A"], "completed": True},
    }

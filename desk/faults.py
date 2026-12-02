"""Deliberate failures for testing the retry path (`desk ask ... --simulate 429`).

The fault is raised *instead of* the real call, as the same exception type botocore raises,
so it goes through exactly the same classification and retry code as a real outage.

Spec format:  KIND        fail every attempt  (e.g. "429")
              KIND:N      fail only the first N attempts, then make the real call (e.g. "429:2")
KIND is one of: 429, 500, timeout, network.
"""
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

SIMULATED_ENDPOINT = "https://bedrock-runtime.simulated.example"


def _client_error(code, status, message):
    return ClientError({"Error": {"Code": code, "Message": message},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, "InvokeModel")


KINDS = {
    "429": lambda: _client_error("ThrottlingException", 429, "Too many requests (simulated)"),
    "500": lambda: _client_error("InternalServerException", 500, "Internal server error (simulated)"),
    "timeout": lambda: ReadTimeoutError(endpoint_url=SIMULATED_ENDPOINT),
    "network": lambda: EndpointConnectionError(endpoint_url=SIMULATED_ENDPOINT),
}


class FaultInjector:
    def __init__(self, kind, times=None):
        if kind not in KINDS:
            raise ValueError(f"unknown fault {kind!r}; use one of: {', '.join(KINDS)}")
        self.kind, self.times, self.raised = kind, times, 0

    @classmethod
    def parse(cls, spec):
        """'429' -> always fail; '429:2' -> fail the first 2 attempts. Empty/None -> no injector."""
        if not spec:
            return None
        kind, _, times = spec.strip().partition(":")
        if times and not times.isdigit():
            raise ValueError(f"bad fault spec {spec!r}; expected KIND or KIND:N")
        return cls(kind, int(times) if times else None)

    def describe(self):
        scope = "every attempt" if self.times is None else f"the first {self.times} attempt(s)"
        return f"{self.kind} on {scope}"

    def maybe_fail(self):
        if self.times is not None and self.raised >= self.times:
            return
        self.raised += 1
        raise KINDS[self.kind]()

import os

# Tests never export spans to runs/traces or to a local Phoenix; test_ch13 turns tracing on with its own exporter.
os.environ.setdefault("DESK_TRACING", "0")

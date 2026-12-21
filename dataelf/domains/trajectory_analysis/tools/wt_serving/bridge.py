"""One bounded JSON request per process; SDK diagnostics never reach the agent."""
from __future__ import annotations

import json
import sys

from dataelf.integrations.wt_serving import create_client, mute_sdk

from .adapter import ServingAdapter, validate

MAX_INPUT = 8192


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("request too large")
        request = json.loads(raw)
        if not isinstance(request, dict) or set(request) != {"tool", "arguments"}:
            raise ValueError("invalid envelope")
        validate(request["tool"], request["arguments"])
        with mute_sdk():
            client = create_client()
            try:
                result = ServingAdapter(client).call(request["tool"], request["arguments"])
            finally:
                client.close()
        envelope = {"isError": False, "result": result}
    except Exception:  # noqa: BLE001 - fail closed without exposing SDK diagnostics
        # Never stringify SDK exceptions, validation input, endpoints or credentials.
        envelope = {"isError": True, "result": {"error": "WT_READ_FAILED"}}
    sys.stdout.write(json.dumps(envelope, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

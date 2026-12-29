"""Fixture codec for the held Muse staged-JSONL planning route."""
from __future__ import annotations

from dataclasses import replace

from .core import Refusal, parse
from .planner_transport import TransportResponse


def decode_muse_fixture(
    raw: bytes, *, session_id: str, expected_model: str, result: TransportResponse,
) -> TransportResponse:
    """Decode a single linked and completed run, not a provider identity assertion."""
    try:
        if not session_id:
            raise ValueError("missing session identity")
        if not raw.endswith(b"\n"):
            return replace(result, text="", finish_reason="incomplete_cli_turn")
        stream = {"kind": "session", "id": session_id}
        run = None
        answer = None
        for expected_sequence, frame in enumerate(raw.splitlines(), 1):
            row = parse(frame)
            if (not isinstance(row, dict) or type(row.get("schema_version")) is not int
                    or row["schema_version"] != 1 or row.get("stream") != stream
                    or type(row.get("sequence")) is not int):
                raise ValueError("invalid session frame")
            if row["sequence"] != expected_sequence:
                return replace(result, text="", finish_reason="invalid_cli_sequence")
            if expected_sequence > 2:
                raise ValueError("extra frame after the terminal")
            payload = row.get("payload")
            if not isinstance(payload, dict):
                raise ValueError("missing frame payload")
            ref = payload.get("run_stream")
            kind = row.get("payload_type")
            if expected_sequence == 1:
                if (kind != "session.run.linked" or not isinstance(ref, dict)
                        or set(ref) != {"kind", "id"} or ref["kind"] != "run"
                        or not isinstance(ref["id"], str) or not ref["id"]):
                    raise ValueError("invalid linked run")
                run = dict(ref)
            else:
                text = payload.get("text")
                # core.parse rejects duplicate keys in the terminal JSON object.
                if (kind != "run.terminal.completed" or ref != run
                        or payload.get("kind") != "run_terminal" or payload.get("terminal") != "completed"
                        or ("model" in payload and payload["model"] != expected_model)
                        or not isinstance(text, str) or not isinstance(parse(text.encode("utf-8")), dict)):
                    raise ValueError("invalid completed run")
                answer = text
        if answer is None:
            return replace(result, text="", finish_reason="incomplete_cli_turn")
    except (Refusal, ValueError, RecursionError):
        return replace(result, text="", finish_reason="invalid_cli_envelope")
    # A fixture frame does not attest serving identity or costs.
    return replace(result, text=answer, finish_reason="stop")

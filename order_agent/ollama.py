"""Opt-in, loopback-only action selection with no customer or order identifiers."""

import json
from http.client import HTTPConnection, HTTPException

from . import ACTIONS


def suggest(case, model):
    if case["state"] != "pending":
        raise ValueError("not eligible for advice")
    schema = {"type": "object", "additionalProperties": False, "required": ["action"],
              "properties": {"action": {"type": "string", "enum": case["options"]}}}
    instructions = {"task": "Pick one internal check for this overdue unshipped order. "
                            "Respond only with an action according to the schema.",
                    "allowed": {a: ACTIONS[a] for a in case["options"]},
                    "facts": case["evidence"], "observed": case["observed"], "schema": schema}
    body = {"model": model, "messages": [{"role": "user", "content": json.dumps(instructions)}],
            "stream": False, "format": schema, "options": {"temperature": 0}}
    connection = HTTPConnection("127.0.0.1", 11434, timeout=60)
    try:
        connection.request("POST", "/api/chat", body=json.dumps(body).encode(),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Ollama status {response.status}; check model name and service")
        answer = json.loads(json.loads(response.read(65536))["message"]["content"])
        if not isinstance(answer, dict) or set(answer) != {"action"}:
            raise ValueError("invalid action response")
        if answer["action"] not in case["options"]:
            raise ValueError("action not allowed")
        return answer["action"]
    except (TypeError, KeyError, HTTPException, OSError, json.JSONDecodeError) as exc:
        raise ValueError("Ollama unavailable or invalid response; no decision saved") from exc
    finally:
        connection.close()

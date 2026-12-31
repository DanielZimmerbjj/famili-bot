"""Outbound-only, single-job client for the Family Budget Hermes profile (stdlib)."""

import hashlib
import http.client
import json
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

JOB_LIMIT = 256 * 1024
RESULT_LIMIT = 64 * 1024


class InvalidRequest(Exception):
    """Never include remote input, exception details or credentials in logs."""


def require(condition):
    if not condition:
        raise InvalidRequest()


def pairing_token():
    token = os.environ.get("FAMILY_RELAY_TOKEN", "")
    if not token:
        path = os.environ["FAMILY_RELAY_TOKEN_FILE"]
        # Only the worker owns this volume. Never reset the pairing on restart.
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                info = os.fstat(f.fileno())
                require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077)
                token = f.read(128).decode("ascii").strip()
        else:
            with os.fdopen(fd, "wb") as f:
                token = secrets.token_hex(32)
                f.write(token.encode("ascii"))
                f.flush()
                os.fsync(f.fileno())
    require(re.fullmatch(r"[0-9a-fA-F]{64}", token))
    return token


def origin(url, *, internal=False):
    u = urlsplit(url.rstrip("/"))
    require(u.hostname and not (u.username or u.password or u.query or u.fragment))
    require(u.scheme == "https" or (internal and u.scheme == "http"))
    require(u.path == "" or (internal and u.path == "/v1"))
    return u.scheme, u.hostname, u.port


@dataclass(frozen=True)
class Config:
    relay: tuple
    gateway: tuple
    model: str
    token_file: Path
    token: str = field(repr=False)

    @classmethod
    def load(cls):
        config = cls(
            origin(os.environ["FAMILY_RELAY_URL"]),
            origin(os.environ["HERMES_BASE_URL"], internal=True),
            os.environ.get("HERMES_MODEL", "gpt-6.1-sol"),
            Path(os.environ["HERMES_TOKEN_FILE"]),
            pairing_token(),
        )
        digest = hashlib.sha256(config.token.encode("ascii")).hexdigest()
        print(f"Family Budget worker fingerprint: {digest}", flush=True)
        return config


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def request(server, path, *, token=None, body=None, timeout=4, limit=4096):
    # Direct connections only. No environment proxies or redirect following.
    scheme, host, port = server
    protocol = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    client = protocol(host, port, timeout=timeout)
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = encode(body)
        require(len(body) <= JOB_LIMIT)
    try:
        client.request("GET" if body is None else "POST", path, body=body, headers=headers)
        response = client.getresponse()
        if response.status in (204, 410):
            return response.status, None
        require(response.status == 200)
        data = response.read(limit + 1)
        require(len(data) <= limit)
        result = json.loads(data)
        require(isinstance(result, dict))
        return 200, result
    finally:
        client.close()


def validate(payload, model):
    require(
        set(payload) == {"model", "stream", "store", "tool_choice", "messages", "response_format"}
    )
    require(payload["model"] == model and payload["tool_choice"] == "none")
    require(payload["store"] is False and payload["stream"] is False)
    system, user = payload["messages"]
    for message, role in ((system, "system"), (user, "user")):
        require(set(message) == {"role", "content"} and message["role"] == role)
        require(isinstance(message["content"], str) and message["content"])
    require(
        system["content"].startswith("Профиль family-budget. Ты помощник по семейному бюджету.")
    )
    require(isinstance(json.loads(user["content"]), dict))
    fmt = payload["response_format"]
    require(set(fmt) == {"type", "json_schema"} and fmt["type"] == "json_schema")
    spec = fmt["json_schema"]
    require(set(spec) == {"name", "strict", "schema"})
    require(spec["name"] == "family_budget" and spec["strict"] is True)
    schema = spec["schema"]
    require(schema["type"] == "object" and schema["additionalProperties"] is False)
    require(schema["required"] == ["result"] and set(schema["properties"]) == {"result"})
    require(len(encode(schema)) <= 32 * 1024)


def check_gateway(config):
    code, health = request(config.gateway, "/healthz")
    require(code == 200 and health.get("ok") is True and health.get("transport") == "provider")
    token = config.token_file.read_text(encoding="ascii").strip()
    require(re.fullmatch(r"[!-~]{1,512}", token))
    return token


def complete(config, payload):
    validate(payload, config.model)
    code, reply = request(
        config.gateway,
        "/v1/chat/completions",
        token=check_gateway(config),
        body=payload,
        timeout=35,
        limit=RESULT_LIMIT,
    )
    require(code == 200)
    (choice,) = reply["choices"]
    message = choice["message"]
    require(choice["finish_reason"] == "stop" and message["role"] == "assistant")
    require(not any(message.get(k) for k in ("tool_calls", "function_call", "refusal")))
    content = message["content"]
    require(isinstance(content, str) and isinstance(json.loads(content)["result"], dict))
    # Do not relay gateway metadata, diagnostics or other fields to Code Jitsu.
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": content,
                },
            }
        ]
    }


def run_once(config):
    check_gateway(config)
    code, job = request(
        config.relay,
        "/api/relay/take",
        token=config.token,
        body={},
        timeout=25,
        limit=JOB_LIMIT,
    )
    if code == 204:
        return
    require(code == 200 and re.fullmatch(r"[a-f0-9]{32}", job["id"]))
    result = {"id": job["id"]}
    try:
        require(set(job) == {"id", "payload"})
        result["response"] = complete(config, job["payload"])
        require(len(encode(result)) <= RESULT_LIMIT)
    except Exception:
        print("Family Budget job rejected or provider unavailable", flush=True)
        result = {"id": job["id"], "error": "provider"}
    # Retry only the delivery of the existing reply, never the inference.
    for attempt in range(3):
        try:
            code, _ = request(
                config.relay,
                "/api/relay/result",
                token=config.token,
                body=result,
                timeout=3,
            )
            require(code in (204, 410))
            return
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2**attempt)


def main():
    try:
        config = Config.load()
    except Exception:
        raise SystemExit("Family Budget worker configuration invalid") from None
    delay = 1
    while True:
        try:
            run_once(config)
            delay = 1
        except Exception:
            print(f"Family Budget worker unavailable. Retry in {delay}s", flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 30)


if __name__ == "__main__":
    main()

# SPDX-License-Identifier: GPL-2.0-only
"""LIF-0601 LIVE provider proof: the local adapter against a real model.

The hermetic suite (tests/test_model_provider.py) proves the protocol
and the local adapter only against injected fake transports returning
recorded responses; it claims no real inference, and until this file
existed no real model provider had ever been proven for LIF-0601.

These tests close that gap.  They run ONLY when the environment names
a real loopback provider endpoint:

    LIFTHRASIR_LIVE_PROVIDER_URL   e.g. http://127.0.0.1:11435
    LIFTHRASIR_LIVE_PROVIDER_MODEL optional; discovered from the
                                   provider's own /api/tags when unset

The transport injected into LocalInferenceAdapter here performs real
HTTP requests (urllib, stdlib) against that endpoint's Ollama-shaped
API and translates the provider's real response fields back into the
adapter's response mapping: the generated text verbatim, the real
prompt/eval token counts as usage, and -- for structured requests --
the model's own JSON text parsed into the structured payload.  No
response is recorded, replayed, or fabricated; without the env var
every test skips, so the hermetic suite is unchanged.

Proven live on purpleraider 2026-11-20 against the Gufo resident
(127.0.0.1:11435) serving gemma-4-26B-A4B-it-heretic Q8_0; see the
LIF-0601 live-proof evidence entry in PROJECT_MEMORY_MAP.md.
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from lifthrasir import modelprovider as mp  # noqa: E402

LIVE_URL = os.environ.get("LIFTHRASIR_LIVE_PROVIDER_URL", "").rstrip("/")
LIVE_MODEL = os.environ.get("LIFTHRASIR_LIVE_PROVIDER_MODEL", "")

pytestmark = pytest.mark.skipif(
    not LIVE_URL,
    reason="no live provider configured "
           "(set LIFTHRASIR_LIVE_PROVIDER_URL to a real loopback "
           "Ollama-shaped endpoint)")


def _http_json(method, path, body=None, timeout=60.0):
    data = None
    headers = {"Content-Type": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(LIVE_URL + path, data=data,
                                 headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _discover_model():
    """Ask the real provider what it serves; never guess."""
    if LIVE_MODEL:
        return LIVE_MODEL, "env"
    tags = _http_json("GET", "/api/tags", timeout=30.0)
    models = tags.get("models") or []
    assert models, "live provider reports no models at /api/tags"
    first = models[0]
    details = first.get("details") or {}
    revision = "{}-{}".format(details.get("quantization_level", "?"),
                              first.get("size", "?"))
    return first["name"], revision


@pytest.fixture(scope="module")
def live_model():
    return _discover_model()


def _unwrap_json_fence(text):
    """Remove one surrounding markdown code fence, if present.

    Real chat models habitually wrap JSON in a ``` fence even when
    asked for the bare object (observed live from Gufo 2026-11-20:
    the format=json option was not enforced and the correct JSON
    arrived fenced).  Unwrapping the fence is transport translation;
    the JSON content remains entirely the model's own.
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1])
    return text


def make_transport():
    """Build the real transport: Lifthrasir payload -> real HTTP call.

    The backend is asked for at most half the protocol output cap in
    real tokens, so the adapter's own (char-estimate) output-cap check
    compares like with like; the cap itself is still enforced by the
    adapter on whatever comes back.  In structured mode the model's
    reply is unwrapped from any markdown fence before it becomes the
    response text, so the text IS the JSON document the model made.
    """
    def transport(payload):
        model, _rev = _discover_model()
        messages = []
        constraints = payload.get("system_constraints") or []
        if constraints:
            messages.append({"role": "system",
                             "content": " ".join(constraints)})
        messages.append({"role": "user", "content": payload["prompt"]})
        body = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": payload["temperature"],
                "num_predict": max(16, payload["max_output_tokens"] // 2),
            },
        }
        if payload.get("output_schema"):
            body["format"] = "json"
        data = _http_json("POST", "/api/chat", body,
                          timeout=float(payload["deadline_s"]))
        text = data["message"]["content"]
        out = {
            "text": text,
            "usage": {
                "input_tokens": data.get("prompt_eval_count"),
                "output_tokens": data.get("eval_count"),
            },
        }
        if payload.get("output_schema"):
            text = _unwrap_json_fence(text)
            out["text"] = text
            out["structured"] = json.loads(text)
        return out
    return transport


def make_adapter(live_model):
    model, revision = live_model
    return mp.LocalInferenceAdapter(
        endpoint=LIVE_URL, transport=make_transport(), enabled=True,
        model_id=model, model_revision=revision)


def make_request(live_model, **overrides):
    model, revision = live_model
    kwargs = dict(task_id="task-live-proof",
                  prompt="In exactly two sentences, explain what a "
                         "write-ahead log is.",
                  model_id=model, model_revision=revision,
                  max_output_tokens=512, deadline_s=900.0)
    kwargs.update(overrides)
    return mp.ModelRequest(**kwargs)


# --- the live proof ---------------------------------------------------------

def test_live_probe_with_real_transport_reports_available(live_model):
    caps = make_adapter(live_model).probe()
    assert caps.provider_name == "local"
    assert caps.available is True and caps.is_local is True
    assert caps.supports_structured_output is True
    disabled = mp.LocalInferenceAdapter(endpoint=LIVE_URL,
                                        transport=make_transport(),
                                        enabled=False)
    assert disabled.probe().available is False


def test_live_generate_completes_with_real_inference(live_model):
    result = mp.run_request(make_adapter(live_model),
                            make_request(live_model))
    assert result.outcome == "completed", result.error
    assert result.performed_inference is True
    assert result.provider_name == "local"
    assert result.model_id == live_model[0]
    assert len(result.text) > 40
    assert "mock response" not in result.text.lower()
    # usage comes from the provider's own counters, not the estimate
    assert result.input_tokens > 0 and result.output_tokens > 0
    assert len(result.provenance_hash) == 64
    assert result.latency_ms > 0


def test_live_structured_output_is_the_models_own_json(live_model):
    request = make_request(
        live_model, task_id="task-live-structured",
        prompt="Answer as one JSON object with keys \"component\" and "
               "\"verdict\". Is a filesystem journal a safety "
               "mechanism? component must be \"journal\" and verdict "
               "must be \"yes\". Output only the JSON object.",
        output_schema="json-object")
    result = mp.run_request(make_adapter(live_model), request)
    assert result.outcome == "completed", result.error
    assert result.performed_inference is True
    assert isinstance(result.structured, dict)
    assert result.structured.get("component") == "journal"
    assert json.loads(result.text) == result.structured


def test_live_context_refs_pass_and_no_citations_invented(live_model):
    request = make_request(live_model, task_id="task-live-citations",
                           context_refs=("ev-live-001",))
    result = mp.run_request(make_adapter(live_model), request)
    assert result.outcome == "completed", result.error
    # the real provider emits no protocol citations; the honest
    # outcome is an empty citation list, never an invented one
    assert result.citations == ()


def test_live_fallback_reaches_the_real_provider(live_model):
    unavailable = mp.LocalInferenceAdapter(endpoint=LIVE_URL,
                                           transport=None, enabled=True)
    result = mp.run_with_fallback(
        [unavailable, make_adapter(live_model)],
        make_request(live_model, task_id="task-live-fallback"))
    assert result.outcome == "completed", result.error
    assert result.performed_inference is True
    assert "mock response" not in result.text.lower()


def test_live_cancelled_token_returns_cancelled(live_model):
    token = mp.CancellationToken()
    token.cancel()
    result = mp.run_request(make_adapter(live_model),
                            make_request(live_model,
                                         task_id="task-live-cancel"),
                            token)
    assert result.outcome == "cancelled"
    assert result.performed_inference is False

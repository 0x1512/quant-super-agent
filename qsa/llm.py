"""LLM adapters for the mining loop — provider-agnostic, offline-testable.

Three implementations (plus one wrapper), zero third-party dependencies:

* :class:`ScriptedLLM` replays a fixed queue of responses — the mining loop
  is fully deterministic and testable in CI with no network, no API key and
  no cost. Every acceptance test runs through this.
* :class:`OpenAICompatLLM` speaks the OpenAI-compatible ``/chat/completions``
  protocol via the standard library, so DeepSeek, OpenAI, vLLM, Ollama and
  friends all plug in with two environment variables:
  ``QSA_LLM_BASE_URL`` and ``QSA_LLM_API_KEY`` (plus ``QSA_LLM_MODEL``).
* :class:`EscalatingLLM` (§2.4) wraps a fast/strong pair: two consecutive
  FAST format failures escalate the call to STRONG exactly once, recorded
  as ``escalated`` in the usage ledger.

Every call is appended to a run log (JSONL: prompt, response, model, sha) —
the run-level counterpart of evidence cards, so an agent run can be
audited, not just trusted. A call that fails on the TRANSPORT face (no
answer at all — timeout, connection refused, queue exhaustion) is
accountable too: it lands as a **tombstone** row (``response=None``,
``response_sha256=None``, ``transport_error`` carrying the verbatim
error text) so the run log mirrors the attempt sequence 1:1 and a
replay can re-align with the recording. A FORMAT failure (an answer
arrived but carries no parseable object) is not a transport hole and
never tombstones — the "one row per answered call" contract is
unchanged for it.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .snapshot import canonical_json, sha256_bytes


class LLMError(RuntimeError):
    pass


class BaseLLM:
    name = "base"

    def __init__(self, run_log: Path | None = None) -> None:
        self.run_log = Path(run_log) if run_log else None
        self._seq = 0

    def complete(self, system: str, user: str) -> str:
        try:
            response = self._complete(system, user)
        except LLMError as exc:
            # Tombstone: a transport-failed call is accountable too —
            # the run log must mirror the attempt sequence 1:1 or a
            # replay cannot re-align with the recording (design §2.4).
            # Token fields stay None, NEVER invented (UsageLedger
            # discipline): an errored call produces no usage row.
            self._log(system, user, None, transport_error=str(exc))
            raise
        self._log(system, user, response)
        return response

    def _complete(self, system: str, user: str) -> str:  # pragma: no cover
        raise NotImplementedError

    def _log(self, system: str, user: str, response: str | None,
             *, transport_error: str | None = None,
             transport_layer: str | None = None,
             transport_model: str | None = None) -> None:
        if not self.run_log:
            return
        self._seq += 1
        entry = {"seq": self._seq, "model": self.name,
                 "prompt_sha256": sha256_bytes((system + "\x00" + user).encode()),
                 "response_sha256": (sha256_bytes(response.encode())
                                     if response is not None else None),
                 "system": system, "user": user, "response": response}
        # Tier visibility (audit 2.3c): the layer/model stamp and the
        # transport_error field exist ONLY on tombstone rows — success
        # rows keep the exact old key set, so canonical_json (sort_keys)
        # keeps them byte-identical to pre-tombstone logs. On a wrapper's
        # tombstone the stamp names the engine that raised
        # (``transport_layer``/``transport_model``); on a plain engine's
        # own tombstone it falls back to the engine's layer/model attrs.
        layer = transport_layer or getattr(self, "layer", None)
        if transport_error is not None and layer is not None:
            entry["layer"] = layer
        if transport_error is not None:
            model = transport_model or getattr(self, "model", None)
            if model is not None:
                entry["model"] = model
        if transport_error is not None:
            entry["transport_error"] = transport_error
        with self.run_log.open("a", encoding="utf-8") as fh:
            fh.write(canonical_json(entry).decode("utf-8") + "\n")


class ScriptedLLM(BaseLLM):
    """Deterministic response queue — the mining loop's test double."""

    name = "scripted"

    def __init__(self, responses: list[str], run_log: Path | None = None) -> None:
        super().__init__(run_log)
        self._responses = list(responses)

    def _complete(self, system: str, user: str) -> str:
        if not self._responses:
            raise LLMError("ScriptedLLM queue exhausted")
        return self._responses.pop(0)


class OpenAICompatLLM(BaseLLM):
    """Minimal OpenAI-compatible chat client over the standard library."""

    #: §2.3 tiered timeout defaults (seconds): FAST covers the measured
    #: long tail (max 60.2s + margin), STRONG covers the deep
    #: generation face. An explicit ``timeout`` argument overrides.
    FAST_TIMEOUT_S = 90.0
    STRONG_TIMEOUT_S = 300.0

    def __init__(self, model: str | None = None, base_url: str | None = None,
                 api_key: str | None = None, temperature: float = 0.0,
                 timeout: float | None = None, run_log: Path | None = None,
                 layer: str = "strong",
                 clock: Callable[[], float] | None = None) -> None:
        super().__init__(run_log)
        self.model = model or os.environ.get("QSA_LLM_MODEL", "")
        self.base_url = (base_url or os.environ.get("QSA_LLM_BASE_URL", "")
                         ).rstrip("/")
        self.api_key = api_key or os.environ.get("QSA_LLM_API_KEY", "")
        self.temperature = temperature
        self.layer = layer
        # §2.3: the timeout default is TIERED (fast 90s / strong 300s);
        # an explicit argument overrides the tier default.
        if timeout is not None:
            self.timeout = float(timeout)
        elif self.layer == "fast":
            self.timeout = self.FAST_TIMEOUT_S
        else:
            self.timeout = self.STRONG_TIMEOUT_S
        self.clock = clock or time.time
        self.name = f"openai-compat:{self.model or 'unset'}"
        # per-call usage (§2.3): extracted from the response body's
        # ``usage`` field — a field the endpoint does not send is
        # recorded as None, NEVER invented. Consumed by UsageLedger.
        self.last_usage: dict[str, Any] | None = None
        if not self.base_url:
            raise LLMError("set QSA_LLM_BASE_URL (or pass base_url) to use "
                           "OpenAICompatLLM")

    def _complete(self, system: str, user: str) -> str:
        payload = {"model": self.model, "temperature": self.temperature,
                   "messages": [{"role": "system", "content": system},
                                {"role": "user", "content": user}]}
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"})
        last_error = ""
        for attempt in range(2):
            started = self.clock()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read())
                content = body["choices"][0]["message"]["content"]
                if not content:
                    raise LLMError("empty completion")
                self.last_usage = _usage_from_body(
                    body, model=self.model, layer=self.layer,
                    latency_s=self.clock() - started)
                return content
            except LLMError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
        self.last_usage = None
        raise LLMError(f"OpenAICompatLLM failed twice ({last_error})")


def _usage_from_body(body: dict[str, Any], *, model: str, layer: str,
                     latency_s: float) -> dict[str, Any]:
    """Pull the usage block out of a chat-completion body. Anything the
    endpoint didn't send stays None — tokens that were never reported
    must not be estimated into existence."""
    usage = body.get("usage") or {}
    prompt = usage.get("prompt_tokens")
    details = usage.get("prompt_tokens_details") or {}
    return {"layer": layer, "model": model,
            "prompt_tokens": prompt,
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "cached_tokens": details.get("cached_tokens"),
            "latency_s": latency_s}


def extract_json(text: str) -> dict[str, Any]:
    """Pull the first balanced JSON object out of an LLM response."""
    start = text.find("{")
    if start < 0:
        raise LLMError(f"no JSON object in response: {text[:120]!r}")
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(text[start:i + 1])
                except json.JSONDecodeError as exc:
                    raise LLMError(f"malformed JSON in response: {exc}") from exc
                if isinstance(obj, dict):
                    return obj
                raise LLMError("JSON payload is not an object")
    raise LLMError("unbalanced JSON in response")


# ------------------------------------------------------------- escalation
FAST_FORMAT_FAILURES = 2         # §2.4: consecutive FAST format failures
                                 # before the call escalates to STRONG


class EscalatingLLM(BaseLLM):
    """The §2.4 escalation rule as a wrapper — the FAST tier's JSON face.

    A JSON consumer (router decision, judgement plane) asks for one
    object. The call goes to FAST; a FORMAT failure — the answer has no
    parseable JSON object, judged mechanically by :func:`extract_json`,
    never by string sniffing — retries the SAME call on FAST once. Two
    consecutive FAST format failures escalate the call to STRONG
    EXACTLY ONCE; there is no escalation loop. A STRONG format failure
    ends the call with :class:`LLMError` (the caller's fallback policy
    takes over, e.g. the offline rule verdict). Transport errors are
    NOT format failures and are never escalated — they propagate
    unchanged.

    Ledger contract (§2.3): ``last_usage`` always carries the ANSWERING
    call's usage plus ``escalated`` — ``False`` when FAST answered,
    ``True`` when the escalation did (the row then carries the STRONG
    layer/model, because those are the tokens actually spent). A call
    that ends in an error leaves ``last_usage`` None (an errored call
    produces no usage row — the UsageLedger discipline).
    """

    name = "escalating"

    def __init__(self, fast: BaseLLM, strong: BaseLLM, *,
                 max_fast_format_failures: int = FAST_FORMAT_FAILURES,
                 run_log: Path | None = None) -> None:
        super().__init__(run_log)
        if int(max_fast_format_failures) < 1:
            raise ValueError("max_fast_format_failures must be >= 1")
        self.fast = fast
        self.strong = strong
        self.layer = getattr(fast, "layer", "fast")
        self.model = getattr(fast, "model", getattr(fast, "name", "fast"))
        self.max_fast_format_failures = int(max_fast_format_failures)
        self.escalations = 0
        # Which tier the in-flight transport error came from: the FAST
        # loop until STRONG is actually entered (set just before its
        # engine call, reset per call). Read ONLY by the transport-face
        # tombstone in ``complete`` to name the failing tier.
        self._strong_was_last = False

    @staticmethod
    def _format_ok(text: str) -> bool:
        try:
            extract_json(text)
        except LLMError:
            return False
        return True

    def _usage_of(self, engine: BaseLLM, *, escalated: bool) -> dict[str, Any]:
        usage = getattr(engine, "last_usage", None)
        if usage is None:
            # The adapter did not report usage: record exactly that
            # (None token fields) instead of guessing.
            usage = {"layer": getattr(engine, "layer", "unknown"),
                     "model": getattr(engine, "model",
                                      getattr(engine, "name", "unknown"))}
        out = dict(usage)
        out["escalated"] = escalated
        return out

    def complete(self, system: str, user: str) -> str:
        text = ""
        self._strong_was_last = False
        try:
            # The try scope is EXACTLY the transport face (audit 2.4-1):
            # these two engine calls are the only statements that can
            # raise a transport LLMError. The STRONG *format*-failure
            # raise below stays OUTSIDE this block — a format failure
            # has an answer and is not a transport hole; tombstoning it
            # would both mislabel the row and change the old behavior.
            for _ in range(self.max_fast_format_failures):
                text = self.fast.complete(system, user)
                if self._format_ok(text):
                    self.last_usage = self._usage_of(self.fast, escalated=False)
                    self._log(system, user, text)
                    return text
            # Two consecutive FAST format failures → STRONG, exactly once.
            self._strong_was_last = True
            text = self.strong.complete(system, user)
        except LLMError as exc:
            # Transport face (NOT a format failure): exactly one
            # tombstone on the wrapper's log — the tier engines stay
            # log-less (provider contract), so this row is the only
            # account of the failed attempt — then propagate unchanged.
            # The tier that raised is named explicitly (audit 2.3c).
            tier = self.strong if self._strong_was_last else self.fast
            self.last_usage = None       # errored call: no usage row
            self._log(system, user, None, transport_error=str(exc),
                      transport_layer=getattr(tier, "layer", None),
                      transport_model=getattr(tier, "model",
                                              getattr(tier, "name", None)))
            raise
        self.escalations += 1
        if not self._format_ok(text):
            self.last_usage = None       # errored call: nothing to audit
            raise LLMError(
                f"escalated STRONG call also failed format ({text[:80]!r})"
                " — no further escalation (§2.4)")
        self.last_usage = self._usage_of(self.strong, escalated=True)
        self._log(system, user, text)
        return text

    def complete_json(self, system: str, user: str) -> dict[str, Any]:
        """The JSON consumer's entry point: complete (with escalation)
        and parse. Raises :class:`LLMError` when even the escalated
        answer carries no JSON object."""
        return extract_json(self.complete(system, user))

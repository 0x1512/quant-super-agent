"""Provider — SUPERAGENT_PLAN #10 (pluggable judgement, zero keys by default).

Selection layer over the LLM adapters: the DEFAULT is the offline
rule engine (deterministic, no network, no key — the whole product is
fully functional without any external dependency, per the 离线铁律).
Setting ``QSA_PROVIDER=gateway`` routes judgement to the gateway YOU
supply: any OpenAI-compatible chat endpoint (a local vLLM or Ollama,
a hosted DeepSeek-style API, anything speaking ``/chat/completions``)
behind ``QSA_GATEWAY_URL`` — one env var, no vendor lock, and the
endpoint never receives anything you don't explicitly point it at.

The offline rule engine is not a stub: it produces deterministic,
auditable completions (a digest + the numbers it can mechanically
extract), which is exactly what the rules-first planes (watchdog,
watch, patrol) consume. :func:`judge` is the wiring point used by
those planes — offline it always defers to the rule verdict, so
flipping the env var can only ever change behaviour through a
recorded, attributable model answer.

    QSA_PROVIDER=gateway QSA_GATEWAY_URL=http://your-endpoint/v1 \
        python -m qsa.provider "question"
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Callable

from . import llm


class RuleLLM(llm.BaseLLM):
    """The offline default: deterministic, auditable, no network."""

    name = "rule-offline"

    def __init__(self, run_log: "Path | None" = None, layer: str = "strong",
                 clock: "Callable[[], float] | None" = None) -> None:
        super().__init__(run_log)
        self.layer = layer
        self.model = "rule-offline"
        # per-call usage (§2.3): the offline rule engine costs nothing, so
        # the honest answer to "how many tokens?" is None — a field the
        # engine doesn't produce is recorded as None, NEVER invented.
        self.last_usage: dict | None = None

    def _complete(self, system: str, user: str) -> str:
        numbers = re.findall(r"-?\d+(?:\.\d+)?", user)
        digest = llm.sha256_bytes((system + "\n" + user).encode())[:16]
        self.last_usage = {"layer": self.layer, "model": self.model,
                           "prompt_tokens": None, "completion_tokens": None,
                           "total_tokens": None, "cached_tokens": None,
                           "latency_s": 0.0}
        return (f"[rule-engine digest={digest}] "
                f"numbers={numbers or 'none'} "
                f"policy=offline-deterministic")


def decision_llm(run_log: "Path | None" = None,
                 layer: str = "fast") -> llm.BaseLLM:
    """The ONE escalation-aware construction point (Phase 3 §1.2).

    * offline (default): the plain :class:`RuleLLM` — byte-identical to
      the pre-Phase-3 face (no wrapper, no escalation, no behavior
      change; every CI test runs through this path).
    * gateway: :class:`llm.EscalatingLLM(fast, strong)` — the FAST tier's
      JSON face with the §2.4 rule (two consecutive FAST format failures
      escalate to STRONG exactly once, ``escalated`` recorded per call).

    Consumers (provider.judge, the worker/router JSON decision planes)
      all take their engine from HERE — the escalation policy exists at
      exactly one construction site, never re-implemented per caller.
    ``run_log`` rides on the WRAPPER (one audit row per answered call,
    the §2.3 ledger contract); the tier engines stay log-less so a
    retried FAST attempt never double-logs.
    """
    mode = os.environ.get("QSA_PROVIDER", "offline").strip().lower()
    if mode == "gateway":
        return llm.EscalatingLLM(fast=get_llm(run_log=None, layer="fast"),
                                 strong=get_llm(run_log=None, layer="strong"),
                                 run_log=run_log)
    return get_llm(run_log=run_log, layer=layer)


def judge(question: str, context: str = "",
          run_log: "Path | None" = None) -> dict:
    """A yes/no judgement with an auditable trail — the wiring point
    between the rule planes and (optionally) a model.

    * offline (default): the RULE VERDICT STANDS — ``answer=yes`` with
      ``by=rule-offline``. No network, no key, byte-identical to the
      pre-provider behavior; every CI test runs through this path.
    * gateway: asks the configured OpenAI-compatible endpoint through
      :func:`decision_llm` (the Phase 3 escalation wiring: FAST twice,
      then STRONG once, on a FORMAT failure — the offline answer and
      the by=fallback chain are unchanged) and returns its answer +
      reason for the caller to record next to its own rule verdict.
    * any gateway failure falls back to the rule verdict, tagged
      ``by=fallback`` — a dead endpoint can never silently change
      behavior, only fail to improve it.

    Returns ``{"answer": "yes"|"no", "by": str, "reason": str}``.
    """
    engine = decision_llm(run_log=run_log)
    if isinstance(engine, RuleLLM):
        return {"answer": "yes", "by": "rule-offline",
                "reason": "offline default: the rule verdict stands"}
    try:
        raw = engine.complete(
            "You are the judgement plane of a quant research agent. "
            "Answer strictly with one JSON object of the form "
            '{"answer": "yes"|"no", "reason": "<one line>"}.',
            f"Context:\n{context}\n\nQuestion: {question}")
        obj = llm.extract_json(raw)
        ans = str(obj.get("answer", "")).strip().lower()
        if ans not in ("yes", "no"):
            raise llm.LLMError(f"unparseable answer {ans!r}")
        return {"answer": ans, "by": f"gateway:{engine.model}",
                "reason": str(obj.get("reason", ""))[:200]}
    except Exception as exc:                      # noqa: BLE001
        return {"answer": "yes", "by": "fallback",
                "reason": f"gateway unavailable ({type(exc).__name__}: "
                          f"{exc}); rule verdict stands"}


def tier_base_url(layer: str) -> str:
    """§2.3 layered endpoint: ``QSA_FAST_BASE_URL`` /
    ``QSA_STRONG_BASE_URL`` (mixed deployments: fast = a local small
    model, strong = remote) → the GLOBAL ``QSA_GATEWAY_URL`` → the
    historic default. With the tier variable unset the global value is
    used — exactly the pre-Phase-2 chain, byte-compatible."""
    tier = os.environ.get(f"QSA_{layer.upper()}_BASE_URL")
    if tier and tier.strip():
        return tier.strip().rstrip("/")
    return (os.environ.get("QSA_GATEWAY_URL", "http://127.0.0.1:8787/v1")
            ).rstrip("/")


def tier_timeout(layer: str) -> float:
    """§2.3 layered timeout: ``QSA_FAST_TIMEOUT_S`` /
    ``QSA_STRONG_TIMEOUT_S`` overrides; unset → the tier default
    (fast 90s covers the measured 60.2s long tail + margin, strong
    300s covers the deep-generation face). A malformed value raises —
    a misconfigured timeout must not silently become 120s."""
    raw = os.environ.get(f"QSA_{layer.upper()}_TIMEOUT_S")
    if raw is None or not raw.strip():
        if layer == "fast":
            return float(llm.OpenAICompatLLM.FAST_TIMEOUT_S)
        return float(llm.OpenAICompatLLM.STRONG_TIMEOUT_S)
    return float(raw)          # ValueError (fail loud) if not a number


def get_llm(run_log: "Path | None" = None, layer: str = "strong") -> llm.BaseLLM:
    """The one selection point. Offline unless explicitly opted in.

    ``layer`` is the Phase 2 routing dimension: ``"fast"`` for the
    high-frequency cheap tier (patrol/watchdog/judgement, most calls) or
    ``"strong"`` for the rare deep-reasoning tier (judge/plan/final
    review). Per OQ-3 the model comes from a two-variable fallback chain:
    ``QSA_FAST_MODEL`` / ``QSA_STRONG_MODEL`` — a variable left unset
    falls back to the generic ``QSA_GATEWAY_MODEL``, and with NOTHING set
    the gateway tier is simply the same single model everywhere (one
    model serving both layers = the Phase 1 behavior, byte-compatible).
    Endpoint and timeout follow §2.3's layered contract
    (:func:`tier_base_url` / :func:`tier_timeout`) — tier env wins,
    unset falls back to the global value with zero behavior change.
    """
    mode = os.environ.get("QSA_PROVIDER", "offline").strip().lower()
    if mode == "gateway":
        base_url = tier_base_url(layer)
        api_key = os.environ.get("QSA_GATEWAY_API_KEY", "local")
        if layer == "fast":
            model = os.environ.get("QSA_FAST_MODEL",
                                   os.environ.get("QSA_GATEWAY_MODEL",
                                                  "default"))
            temperature = 0.0
        else:
            model = os.environ.get("QSA_STRONG_MODEL",
                                   os.environ.get("QSA_GATEWAY_MODEL",
                                                  "default"))
            temperature = float(os.environ.get("QSA_STRONG_TEMPERATURE", "0.0"))
        return llm.OpenAICompatLLM(base_url=base_url, api_key=api_key,
                                   model=model, run_log=run_log,
                                   layer=layer, temperature=temperature,
                                   timeout=tier_timeout(layer))
    if mode != "offline":
        raise llm.LLMError(f"unknown QSA_PROVIDER {mode!r} "
                           f"(use 'offline' or 'gateway')")
    return RuleLLM(run_log=run_log, layer=layer)


def main(argv: list[str] | None = None) -> int:            # pragma: no cover
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("usage: python -m qsa.provider \"question\"")
        return 2
    engine = get_llm()
    print(f"[provider] {engine.name}")
    print(engine.complete("You are the quant super agent's rule engine.",
                          " ".join(args)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Jev, one noul per tweet.

Two sources behind one function:

  real   POST https://api.typesafe.ai/v1/systemone with TYPESAFE_API_KEY,
         wire shape as transcribed in packages/jev-mock/src/protocol.ts.
         Untested from this sandbox (no network to typesafe.ai). Responses
         are cached to cache/jev-<hash>.json so a run is paid for once.
  mock   synthetic data only. A noisy view of the oracle, pushed toward "yes":
         z = logit(p_true) + N(0, 0.7); p = sigmoid(z + 0.5). The bias mirrors
         the one independent evaluation's finding that Jev's binary
         probabilities over-predict yes. It is a placeholder with the right
         shape, not a claim about Jev; every figure labels it as a mock.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

import numpy as np

from .metrics import logit, sigmoid

CACHE = Path(__file__).resolve().parent.parent / "cache"
ENDPOINT = "https://api.typesafe.ai/v1/systemone"
MODEL = os.environ.get("JEV_MODEL", "jev-latest")
KEYCHAIN_SERVICE = "typesafe-api"
KEYCHAIN_ACCOUNT = "jev-bench"

QUESTION = {
    "real_disaster": {
        "type": "noul",
        "instructions": "Is this tweet reporting a real disaster, emergency or accident that is happening or just happened?",
        "criteria": {
            "true": "A real event: fire, flood, crash, attack, outbreak, storm damage, casualties.",
            "false": "Figurative use, jokes, song or film titles, products, drills, history, or general talk.",
        },
    }
}


def _api_key() -> str | None:
    """Resolve Jev API key in memory: TYPESAFE_API_KEY env var, else macOS Keychain.
    Never written to disk, cache files, or logs."""
    env_key = os.environ.get("TYPESAFE_API_KEY")
    if env_key:
        return env_key.strip()
    try:
        out = subprocess.check_output(
            [
                "security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                KEYCHAIN_ACCOUNT,
                "-w",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or None
    except Exception:
        return None


def available() -> bool:
    return bool(_api_key())


def _call(text: str, client, questions: dict) -> dict[str, float]:
    r = client.post(ENDPOINT, json={"state": text, "model": MODEL, "questions": questions}, timeout=30)
    r.raise_for_status()
    answers = r.json()["answers"]
    return {k: float(v["noul"]) for k, v in answers.items()}


def score_questions(
    texts: list[str],
    questions: dict,
    concurrency_pause: float = 0.0,
    max_workers: int = 6,
) -> dict[str, np.ndarray]:
    """Score a batch of texts against one or more Jev `noul` questions, cached by
    (model, questions, texts). Returns {question_key: np.ndarray}."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import httpx

    api_key = _api_key()
    if not api_key:
        raise RuntimeError(
            f"Jev API key not found in TYPESAFE_API_KEY or macOS Keychain (-s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT})"
        )

    CACHE.mkdir(exist_ok=True)
    key = hashlib.sha1(json.dumps([MODEL, questions, texts], sort_keys=True).encode()).hexdigest()[:16]
    f = CACHE / f"jev-{key}.json"
    done = json.loads(f.read_text()) if f.exists() else {}
    headers = {"Authorization": f"Bearer {api_key}"}
    qkeys = list(questions.keys())
    todo = [(i, t) for i, t in enumerate(texts) if str(i) not in done]

    if todo:
        print(f"  jev scoring {len(todo)}/{len(texts)} uncached rows (cache={f.name})...", flush=True)
        with httpx.Client(headers=headers, limits=httpx.Limits(max_connections=max_workers + 2)) as client:
            def run_one(item):
                idx, txt = item
                for attempt in range(4):
                    try:
                        res = _call(txt, client, questions)
                        if concurrency_pause:
                            time.sleep(concurrency_pause)
                        return idx, res
                    except Exception:
                        if attempt == 3:
                            raise
                        time.sleep(2 ** attempt)

            completed = 0
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futs = [ex.submit(run_one, item) for item in todo]
                for fut in as_completed(futs):
                    idx, res = fut.result()
                    done[str(idx)] = res
                    completed += 1
                    if completed % 50 == 0 or completed == len(todo):
                        f.write_text(json.dumps(done))
                        print(f"  jev progress: {completed}/{len(todo)}", flush=True)
    f.write_text(json.dumps(done))
    return {q: np.array([done[str(i)][q] for i in range(len(texts))], dtype=float) for q in qkeys}


def score_real(texts: list[str], concurrency_pause: float = 0.0) -> np.ndarray:
    res = score_questions(texts, QUESTION, concurrency_pause=concurrency_pause)
    return res["real_disaster"]


def score_mock(p_true: np.ndarray, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    z = logit(p_true) + rng.normal(0, 0.7, len(p_true))
    return sigmoid(z + 0.5)

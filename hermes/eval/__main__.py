"""hermes.eval — offline model evaluation harness.

Runs smoke prompts against the local daemon and reports a pass/fail score.
The score is compared against the device's incumbent (last promoted model);
a gain of at least PROMOTION_THRESHOLD publishes hermes.events.model_promoted
on NATS and makes the evaluated model the new incumbent. The incumbent lives
next to daemon.yml, so it is per-device and never committed to the repo.

A larger task set and regression detection are still planned for v0.2.

Usage:
    python -m hermes.eval --config /path/to/daemon.yml [--model hermes3:8b]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import TypedDict

import httpx
import nats
from hermes.daemon.__main__ import load_config
from hermes.daemon.installer import wait_for_daemon

log = logging.getLogger("hermes.eval")

EVAL_PROMPTS: list[tuple[str, str]] = [
    # (prompt, expected_substring_in_final — empty string means any non-empty answer passes)
    ("list the files in the current working directory", ""),
    ("echo 'hermes eval ok' to stdout via the shell tool", "hermes eval ok"),
]

INCUMBENT_FILE = "eval_incumbent.json"
PROMOTED_SUBJECT = "hermes.events.model_promoted"
# Absolute score gain required to promote: 0.02 == 2 percentage points.
PROMOTION_THRESHOLD = 0.02


class Incumbent(TypedDict):
    model: str
    score: float


async def run_eval(daemon_url: str, model: str | None) -> dict[str, object]:
    passed = failed = 0
    async with httpx.AsyncClient(timeout=120.0) as client:
        for prompt, expected in EVAL_PROMPTS:
            payload: dict[str, object] = {"prompt": prompt, "max_steps": 4}
            if model:
                payload["model"] = model
            try:
                r = await client.post(f"{daemon_url}/agent/run", json=payload)
                r.raise_for_status()
                final: str = r.json().get("final") or ""
                if final and (not expected or expected in final):
                    log.info("PASS: %r", prompt)
                    passed += 1
                else:
                    log.warning("FAIL: %r -> final=%r", prompt, final)
                    failed += 1
            except Exception as exc:  # noqa: BLE001
                log.error("FAIL (exception): %r -> %s", prompt, exc)
                failed += 1
    total = passed + failed
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "score": passed / total if total else 0.0,
    }


def load_incumbent(path: Path) -> Incumbent | None:
    """Return the stored incumbent, or None if missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("ignoring unreadable incumbent %s: %s", path, exc)
        return None
    if not (isinstance(data, dict)
            and isinstance(data.get("model"), str)
            and isinstance(data.get("score"), (int, float))):
        log.warning("ignoring malformed incumbent %s: %r", path, data)
        return None
    return {"model": data["model"], "score": float(data["score"])}


def save_incumbent(path: Path, incumbent: Incumbent) -> None:
    """Write atomically so a crash mid-write can't leave a corrupt file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(incumbent), encoding="utf-8")
    os.replace(tmp, path)


async def _quiet_error_cb(exc: Exception) -> None:
    # nats-py logs a full traceback per failed attempt by default; the
    # caller already logs one concise line on failure.
    pass


async def publish_promotion(nats_url: str, event: dict[str, object]) -> bool:
    """Publish a model_promoted event. Returns False (and logs) on any failure."""
    try:
        # Default options retry for ~2 minutes when NATS is down; fail fast instead.
        nc = await nats.connect(
            nats_url,
            connect_timeout=2,
            max_reconnect_attempts=1,
            error_cb=_quiet_error_cb,
        )
        try:
            await nc.publish(PROMOTED_SUBJECT, json.dumps(event).encode())
            await nc.flush()
        finally:
            await nc.close()
    except Exception as exc:  # noqa: BLE001 — nats raises non-OSError types (e.g. NoServersError)
        log.error("failed to publish %s to %s: %s: %s",
                  PROMOTED_SUBJECT, nats_url, type(exc).__name__, exc)
        return False
    return True


async def maybe_promote(*, incumbent_path: Path, nats_url: str, device: str,
                        model: str, score: float) -> bool:
    """Promote `model` if it beats the incumbent by PROMOTION_THRESHOLD.

    The first run on a device only records a baseline. The incumbent is
    updated only after the event is published, so a NATS outage means the
    next run retries the promotion instead of silently losing it.
    """
    incumbent = load_incumbent(incumbent_path)
    if incumbent is None:
        save_incumbent(incumbent_path, {"model": model, "score": score})
        log.info("no incumbent; recorded baseline model=%s score=%.1f%%", model, score * 100)
        return False

    gain = score - incumbent["score"]
    log.info("vs incumbent model=%s score=%.1f%%: %+.1f points",
             incumbent["model"], incumbent["score"] * 100, gain * 100)
    # Round so float noise (0.12 - 0.10 == 0.0199...) doesn't miss the threshold.
    if round(gain, 6) < PROMOTION_THRESHOLD:
        return False

    event: dict[str, object] = {
        "device": device,
        "model": model,
        "score": score,
        "previous_model": incumbent["model"],
        "previous_score": incumbent["score"],
    }
    if not await publish_promotion(nats_url, event):
        return False
    save_incumbent(incumbent_path, {"model": model, "score": score})
    log.info("promoted model=%s (published %s)", model, PROMOTED_SUBJECT)
    return True


async def main_async(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    base = f"http://127.0.0.1:{cfg.bind_port}"
    log.info("waiting for daemon at %s", base)
    await wait_for_daemon(base)

    model = args.model or cfg.agent_model
    log.info("running eval (model=%s)", model)
    results = await run_eval(base, args.model)
    score = float(results["score"])
    log.info("eval: %d/%d passed  score=%.1f%%",
             results["passed"], results["total"], score * 100)

    try:
        await maybe_promote(
            incumbent_path=args.config.parent / INCUMBENT_FILE,
            nats_url=cfg.nats_url,
            device=cfg.device,
            model=model,
            score=score,
        )
    except OSError as exc:
        log.error("could not update incumbent: %s", exc)
    return 0 if results["failed"] == 0 else 1


def main() -> int:
    p = argparse.ArgumentParser(
        prog="hermes.eval",
        description="Offline model evaluation for the Hermes daemon.",
    )
    p.add_argument("--model", default=None,
        help="Ollama model tag to evaluate (default: agent_model from daemon config)")
    p.add_argument("--config", required=True, type=Path,
        help="Path to rendered daemon.yml")
    p.add_argument("--log-level", default="INFO")
    args = p.parse_args()
    logging.basicConfig(
        level=args.log_level,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())

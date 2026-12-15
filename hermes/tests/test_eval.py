"""Tests for hermes.eval — incumbent persistence and model promotion."""
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hermes.eval import __main__ as ev
from nats.errors import NoServersError


def _write(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _promote(path: Path, score: float, model: str = "new:8b"):
    return ev.maybe_promote(incumbent_path=path, nats_url="nats://x:4222",
                            device="g14", model=model, score=score)


class TestIncumbentFile:
    def test_missing_returns_none(self, tmp_path: Path):
        assert ev.load_incumbent(tmp_path / "nope.json") is None

    @pytest.mark.parametrize("content", ["{not json", '"str"', '{"model": 1, "score": 0.5}',
                                         '{"model": "m"}'])
    def test_corrupt_or_malformed_returns_none(self, tmp_path: Path, content: str):
        path = tmp_path / "inc.json"
        path.write_text(content, encoding="utf-8")
        assert ev.load_incumbent(path) is None

    def test_roundtrip_leaves_no_temp_file(self, tmp_path: Path):
        path = tmp_path / "inc.json"
        ev.save_incumbent(path, {"model": "m", "score": 0.5})
        assert ev.load_incumbent(path) == {"model": "m", "score": 0.5}
        assert [p.name for p in tmp_path.iterdir()] == ["inc.json"]


@pytest.mark.asyncio
class TestMaybePromote:
    async def test_first_run_records_baseline_without_publishing(self, tmp_path: Path):
        path = tmp_path / "inc.json"
        with patch.object(ev, "publish_promotion", new_callable=AsyncMock) as pub:
            assert await _promote(path, 0.5) is False
        pub.assert_not_called()
        assert ev.load_incumbent(path) == {"model": "new:8b", "score": 0.5}

    async def test_below_threshold_keeps_incumbent(self, tmp_path: Path):
        path = tmp_path / "inc.json"
        _write(path, {"model": "old:8b", "score": 0.50})
        with patch.object(ev, "publish_promotion", new_callable=AsyncMock) as pub:
            assert await _promote(path, 0.515) is False
        pub.assert_not_called()
        assert ev.load_incumbent(path)["model"] == "old:8b"

    async def test_regression_does_not_promote(self, tmp_path: Path):
        path = tmp_path / "inc.json"
        _write(path, {"model": "old:8b", "score": 1.0})
        with patch.object(ev, "publish_promotion", new_callable=AsyncMock) as pub:
            assert await _promote(path, 0.5) is False
        pub.assert_not_called()

    async def test_exact_threshold_promotes_despite_float_noise(self, tmp_path: Path):
        path = tmp_path / "inc.json"
        _write(path, {"model": "old:8b", "score": 0.10})  # 0.12 - 0.10 == 0.0199... in floats
        with patch.object(ev, "publish_promotion", new_callable=AsyncMock, return_value=True):
            assert await _promote(path, 0.12) is True

    async def test_promotion_publishes_event_and_updates_incumbent(self, tmp_path: Path):
        path = tmp_path / "inc.json"
        _write(path, {"model": "old:8b", "score": 0.5})
        with patch.object(ev, "publish_promotion", new_callable=AsyncMock,
                          return_value=True) as pub:
            assert await _promote(path, 1.0) is True
        pub.assert_awaited_once_with("nats://x:4222", {
            "device": "g14", "model": "new:8b", "score": 1.0,
            "previous_model": "old:8b", "previous_score": 0.5,
        })
        assert ev.load_incumbent(path) == {"model": "new:8b", "score": 1.0}

    async def test_failed_publish_keeps_incumbent_for_retry(self, tmp_path: Path):
        path = tmp_path / "inc.json"
        _write(path, {"model": "old:8b", "score": 0.5})
        with patch.object(ev, "publish_promotion", new_callable=AsyncMock, return_value=False):
            assert await _promote(path, 1.0) is False
        assert ev.load_incumbent(path) == {"model": "old:8b", "score": 0.5}


@pytest.mark.asyncio
class TestPublishPromotion:
    async def test_publishes_json_to_subject_and_closes(self):
        nc = MagicMock(publish=AsyncMock(), flush=AsyncMock(), close=AsyncMock())
        with patch.object(ev.nats, "connect", new_callable=AsyncMock, return_value=nc):
            assert await ev.publish_promotion("nats://x:4222", {"model": "m"}) is True
        nc.publish.assert_awaited_once_with(ev.PROMOTED_SUBJECT, b'{"model": "m"}')
        nc.close.assert_awaited_once()

    async def test_nats_down_returns_false(self):
        # NoServersError is not an OSError — this must not escape.
        with patch.object(ev.nats, "connect", new_callable=AsyncMock,
                          side_effect=NoServersError()):
            assert await ev.publish_promotion("nats://x:4222", {}) is False

    async def test_publish_failure_still_closes_connection(self):
        nc = MagicMock(publish=AsyncMock(side_effect=RuntimeError("boom")), close=AsyncMock())
        with patch.object(ev.nats, "connect", new_callable=AsyncMock, return_value=nc):
            assert await ev.publish_promotion("nats://x:4222", {}) is False
        nc.close.assert_awaited_once()

from __future__ import annotations

from datetime import datetime, timedelta, UTC
from pathlib import Path

from nexus.startup.sequencer import SignalBinding
from nexus.strategy.action import Action
from nexus.strategy.params import StrategyParams
from nexus.strategy.signal import Signal

from praxis.replay.materialize_bar_frames import materialize_bar_frames
from praxis.replay.replay_clock import ReplayClock

_SERIES = 'time_15m'
_INTERVAL = 900
_NS = 1_000_000_000


class _RecordingRunner:
    def __init__(self) -> None:
        self.signals: list[Signal] = []

    def dispatch_signal(
        self,
        _strategy_id: str,
        signal: Signal,
        _params: StrategyParams,
        _context: object,
    ) -> list[Action]:
        self.signals.append(signal)
        return []


def _open_ns(settle: datetime) -> int:
    return int((settle - timedelta(seconds=_INTERVAL)).timestamp() * _NS)


def test_predict_loop_reads_materialized_frames(tmp_path: Path) -> None:
    from nexus.strategy.predict_loop import PredictLoop

    conduit_dir = tmp_path / 'conduit'
    arrow_dir = tmp_path / 'arrow'
    settle = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    ts = _open_ns(settle)

    materialize_bar_frames(
        conduit_dir=conduit_dir,
        arrow_dir=arrow_dir,
        series=_SERIES,
        generated_at=settle,
        ohlcv_rows=[(ts, 63900.0, 64000.0)],
        prediction_rows=[(ts, 1, 0.91)],
    )

    runner = _RecordingRunner()
    clock = ReplayClock(settle)
    loop = PredictLoop(
        runner=runner,
        signal_bindings=[SignalBinding(strategy_id='strat', series=_SERIES, interval_seconds=_INTERVAL)],
        context_provider=lambda _strategy_id: None,
        action_submit=None,
        conduit_dir=conduit_dir,
        arrow_dir=arrow_dir,
        clock=clock.now,
    )

    loop.tick_once(SignalBinding(strategy_id='strat', series=_SERIES, interval_seconds=_INTERVAL))

    assert len(runner.signals) == 1
    signal = runner.signals[0]
    assert signal.values['_preds'] == 1
    assert signal.values['close'] == 64000.0
    assert signal.values['_probs'] == 0.91


def test_dollar_frame_carries_start_ts_for_family_detection(tmp_path: Path) -> None:
    from decimal import Decimal

    import polars as pl

    from praxis.arrow_price_store import ArrowPriceStore

    conduit_dir = tmp_path / 'conduit'
    arrow_dir = tmp_path / 'arrow'
    settle = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    settle_ns = int(settle.timestamp() * _NS)
    open_ns = settle_ns - 400 * _NS

    materialize_bar_frames(
        conduit_dir=conduit_dir,
        arrow_dir=arrow_dir,
        series='dollar_60M',
        generated_at=settle,
        ohlcv_rows=[(settle_ns, 63900.0, 64000.0)],
        prediction_rows=[(settle_ns, 1, 0.9)],
        start_ts=[open_ns],
    )

    frame = pl.read_ipc(arrow_dir / 'dollar_60M' / 'latest.arrow')
    assert 'start_ts' in frame.columns

    clock = ReplayClock(settle)
    store = ArrowPriceStore(arrow_dir, clock=clock.now)

    assert store.latest_close('dollar_60M', 300) == Decimal('64000.0')


def test_no_dispatch_when_manifest_stale(tmp_path: Path) -> None:
    from nexus.strategy.predict_loop import PredictLoop

    conduit_dir = tmp_path / 'conduit'
    arrow_dir = tmp_path / 'arrow'
    settle = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    ts = _open_ns(settle)

    materialize_bar_frames(
        conduit_dir=conduit_dir,
        arrow_dir=arrow_dir,
        series=_SERIES,
        generated_at=settle,
        ohlcv_rows=[(ts, 63900.0, 64000.0)],
        prediction_rows=[(ts, 1, 0.91)],
    )

    runner = _RecordingRunner()
    far_future = ReplayClock(settle + timedelta(seconds=3600))
    loop = PredictLoop(
        runner=runner,
        signal_bindings=[SignalBinding(strategy_id='strat', series=_SERIES, interval_seconds=_INTERVAL)],
        context_provider=lambda _strategy_id: None,
        action_submit=None,
        conduit_dir=conduit_dir,
        arrow_dir=arrow_dir,
        clock=far_future.now,
    )

    loop.tick_once(SignalBinding(strategy_id='strat', series=_SERIES, interval_seconds=_INTERVAL))

    assert runner.signals == []


def test_prediction_frame_writes_none_as_null(tmp_path: Path) -> None:
    import polars as pl

    conduit_dir = tmp_path / 'conduit'
    arrow_dir = tmp_path / 'arrow'
    settle = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    first = _open_ns(settle) - _INTERVAL * _NS
    second = _open_ns(settle)

    materialize_bar_frames(
        conduit_dir=conduit_dir,
        arrow_dir=arrow_dir,
        series=_SERIES,
        generated_at=settle,
        ohlcv_rows=[(first, 63800.0, 63900.0), (second, 63900.0, 64000.0)],
        prediction_rows=[(first, 1, None), (second, None, None)],
    )

    frame = pl.read_ipc(conduit_dir / _SERIES / 'predictions.arrow')

    assert frame['prediction'].to_list() == [1, None]
    assert frame['probability'].to_list() == [None, None]
    assert frame['reason_code'].to_list() == [0, 0]


def test_publish_signed_binding(tmp_path: Path) -> None:
    import json

    import polars as pl
    from nexus.strategy.trade_contract import contract_digest
    from praxis.replay.replay_contract import ReplayContract, replay_contract

    fixture = json.loads((Path(__file__).parent / 'fixtures/cash_spot_golden.json').read_bytes())
    contract = fixture['cases'][0]['contract']
    binding = ReplayContract('target_exposure', contract_digest(contract), contract)
    bar = next(row for row in fixture['bars'] if 0 < row['target'] < 1)
    root = tmp_path / 'conduit'
    ts = bar['start_ns']
    materialize_bar_frames(
        conduit_dir=root, arrow_dir=tmp_path / 'arrow', series=_SERIES,
        generated_at=datetime.fromtimestamp(ts / _NS, tz=UTC),
        ohlcv_rows=[(ts, bar['open'], bar['close'])],
        prediction_rows=[(ts, bar['target'], None)], binding=binding,
    )
    assert replay_contract(root, _SERIES) == binding
    entry = json.loads((root / 'serving_manifest.json').read_bytes())['series'][_SERIES]
    assert pl.read_ipc(root / entry['path'])['prediction'][0] == bar['target']


def test_replace_and_restore_contract(tmp_path: Path) -> None:
    import json

    from nexus.strategy.trade_contract import contract_digest

    from praxis.replay.materialize_bar_frames import publish_binding
    from praxis.replay.replay_contract import BINARY, ReplayContract, replay_contract

    fixture = json.loads((Path(__file__).parent / 'fixtures/cash_spot_golden.json').read_bytes())
    bindings = [
        ReplayContract('target_exposure', contract_digest(case['contract']), case['contract'])
        for case in fixture['cases']
    ]
    for binding in (bindings[0], bindings[1], BINARY, bindings[2], bindings[0]):
        publish_binding(tmp_path, _SERIES, datetime.now(UTC), binding)
        loaded = replay_contract(tmp_path, _SERIES)
        assert loaded == binding
        assert loaded.frame_name == 'predictions.arrow'

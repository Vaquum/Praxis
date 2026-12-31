from __future__ import annotations

import asyncio
from pathlib import Path

import polars as pl
import pytest
from aiohttp.test_utils import TestClient, TestServer

from praxis.replay.replay_api import _is_loopback, build_replay_app

_STRATEGY_SOURCE = '''
from __future__ import annotations

from decimal import Decimal

from nexus.strategy import Action, Strategy, StrategyContext, StrategyParams
from nexus.strategy.action import ActionType
from nexus.strategy.signal import Signal
from nexus.core.domain.enums import OrderSide
from nexus.core.domain.order_types import ExecutionMode, OrderType

_DEADLINE = 60
_QUOTE = Decimal("1000")


class Strategy(Strategy):

    def on_save(self):
        return b""

    def on_load(self, data):
        pass

    def on_startup(self, params, context):
        return []

    def on_signal(self, signal, params, context):
        pred = signal.get("_preds")

        if pred == 1 and not context.positions:
            return [
                Action(
                    action_type=ActionType.ENTER,
                    direction=OrderSide.BUY,
                    quote_qty=_QUOTE,
                    execution_mode=ExecutionMode.SINGLE_SHOT,
                    order_type=OrderType.MARKET,
                    deadline=_DEADLINE,
                    reference_price=Decimal(str(signal.get("close"))),
                ),
            ]

        if pred == 0 and context.positions:
            position = context.positions[0]
            remaining = position.size - position.pending_exit
            return [
                Action(
                    action_type=ActionType.EXIT,
                    direction=OrderSide.SELL,
                    size=remaining,
                    execution_mode=ExecutionMode.SINGLE_SHOT,
                    order_type=OrderType.MARKET,
                    deadline=_DEADLINE,
                    trade_id=position.trade_id,
                ),
            ]

        return []

    def on_outcome(self, outcome, params, context):
        return []

    def on_timer(self, timer_id, params, context):
        return []

    def on_shutdown(self, params, context):
        return []
'''

_NS = 1_000_000_000
_INTERVAL = 900
_POLL_ATTEMPTS = 100
_POLL_DELAY = 0.2


def _write_frames(root: Path) -> tuple[Path, Path]:
    arrow_dir = root / 'arrow'
    conduit_dir = root / 'conduit'
    (arrow_dir / 'time_15m').mkdir(parents=True)
    (conduit_dir / 'time_15m').mkdir(parents=True)

    opens = [1000 * _NS, 1900 * _NS]

    pl.DataFrame(
        {'ts': opens, 'open': [59900.0, 60900.0], 'close': [60000.0, 61000.0]},
        schema={'ts': pl.Int64, 'open': pl.Float64, 'close': pl.Float64},
    ).write_ipc(arrow_dir / 'time_15m' / 'latest.arrow')

    pl.DataFrame(
        {
            'ts': opens,
            'prediction': [1, 0],
            'probability': [0.9, 0.1],
            'reason_code': [0, 0],
        },
        schema={
            'ts': pl.Int64,
            'prediction': pl.Int64,
            'probability': pl.Float64,
            'reason_code': pl.Int64,
        },
    ).write_ipc(conduit_dir / 'time_15m' / 'latest.arrow')

    return arrow_dir, conduit_dir


def _payload() -> dict[str, object]:
    return {
        'series': 'time_15m',
        'interval_seconds': _INTERVAL,
        'symbol': 'BTCUSDT',
        'account_id': 'replay-acc',
        'capital_pool': '10000',
        'start': '1970-01-01T00:00:00Z',
        'end': '2100-01-01T00:00:00Z',
        'strategy_source': _STRATEGY_SOURCE,
        'filters': {
            'tick_size': '0.01',
            'lot_step': '0.00001',
            'lot_min': '0.00001',
            'lot_max': '9000',
            'min_notional': '10',
        },
    }


@pytest.mark.asyncio
async def test_post_then_poll_completes(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    async with TestClient(TestServer(app)) as client:
        post = await client.post('/replay', json=_payload())
        assert post.status == 202
        run_id = (await post.json())['run_id']

        for _ in range(_POLL_ATTEMPTS):
            got = await client.get(f'/replay/{run_id}')
            body = await got.json()
            if body['status'] != 'running':
                break
            await asyncio.sleep(_POLL_DELAY)

        assert body['status'] == 'done', body
        assert body['result']['fills'] == 2
        assert body['result']['bars'] == 2


@pytest.mark.asyncio
async def test_done_response_includes_report_metrics_and_trades_json(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    async with TestClient(TestServer(app)) as client:
        post = await client.post('/replay', json=_payload())
        run_id = (await post.json())['run_id']

        for _ in range(_POLL_ATTEMPTS):
            got = await client.get(f'/replay/{run_id}')
            body = await got.json()
            if body['status'] != 'running':
                break
            await asyncio.sleep(_POLL_DELAY)

        assert body['status'] == 'done', body
        result = body['result']
        metrics = result['metrics']
        trades = result['trades']

        assert metrics['trade_count'] == 1
        assert metrics['win_rate'] == '100'
        assert metrics['avg_loss'] is None
        assert metrics['profit_factor'] is None
        assert len(trades) == 1
        assert trades[0]['bars_held'] == 1

        for key in (
            'gross_pnl', 'net_pnl', 'total_fees', 'pnl_pct',
            'max_drawdown_pct', 'exposure_pct', 'final_equity', 'open_position_qty',
        ):
            assert isinstance(metrics[key], str)

        for key in (
            'entry_price', 'exit_price', 'qty', 'gross_pnl', 'fees', 'net_pnl', 'return_pct',
        ):
            assert isinstance(trades[0][key], str)


@pytest.mark.asyncio
async def test_unknown_run_id_returns_404(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    async with TestClient(TestServer(app)) as client:
        got = await client.get('/replay/nope')
        assert got.status == 404


def test_loopback_predicate() -> None:
    assert _is_loopback('127.0.0.1') is True
    assert _is_loopback('::1') is True
    assert _is_loopback('8.8.8.8') is False
    assert _is_loopback(None) is False


@pytest.mark.asyncio
async def test_malformed_json_rejected(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    async with TestClient(TestServer(app)) as client:
        post = await client.post(
            '/replay', data='not json',
            headers={'Content-Type': 'application/json'},
        )
        assert post.status == 400


@pytest.mark.asyncio
async def test_bad_decimal_rejected(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    payload = _payload()
    payload['capital_pool'] = 'not-a-number'

    async with TestClient(TestServer(app)) as client:
        post = await client.post('/replay', json=payload)
        assert post.status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('mutate', 'value'),
    [
        ('capital_pool', 'NaN'),
        ('capital_pool', 'Infinity'),
        ('capital_pool', '0'),
        ('interval_seconds', 0),
    ],
)
async def test_non_finite_or_nonpositive_rejected(
    tmp_path: Path, mutate: str, value: object,
) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    payload = _payload()
    payload[mutate] = value

    async with TestClient(TestServer(app)) as client:
        post = await client.post('/replay', json=payload)
        assert post.status == 400


@pytest.mark.asyncio
async def test_zero_lot_step_rejected(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    payload = _payload()
    payload['filters']['lot_step'] = '0'

    async with TestClient(TestServer(app)) as client:
        post = await client.post('/replay', json=payload)
        assert post.status == 400


@pytest.mark.asyncio
async def test_start_after_end_rejected(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    payload = _payload()
    payload['start'] = '2030-01-01T00:00:00Z'
    payload['end'] = '2020-01-01T00:00:00Z'

    async with TestClient(TestServer(app)) as client:
        post = await client.post('/replay', json=payload)
        assert post.status == 400


@pytest.mark.asyncio
async def test_empty_range_rejected(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    payload = _payload()
    payload['start'] = '2099-01-01T00:00:00Z'

    async with TestClient(TestServer(app)) as client:
        post = await client.post('/replay', json=payload)
        assert post.status == 400


@pytest.mark.asyncio
async def test_null_prediction_rejected_before_the_run(tmp_path: Path) -> None:
    arrow_dir, conduit_dir = _write_frames(tmp_path)
    pl.DataFrame(
        {
            'ts': [1000 * _NS, 1900 * _NS],
            'prediction': [1, None],
            'probability': [0.9, None],
            'reason_code': [0, 0],
        },
        schema={
            'ts': pl.Int64,
            'prediction': pl.Int64,
            'probability': pl.Float64,
            'reason_code': pl.Int64,
        },
    ).write_ipc(conduit_dir / 'time_15m' / 'latest.arrow')
    app = build_replay_app(
        arrow_dir=arrow_dir, conduit_dir=conduit_dir, work_root=tmp_path / 'runs',
    )

    async with TestClient(TestServer(app)) as client:
        post = await client.post('/replay', json=_payload())
        body = await post.json()

    assert post.status == 400
    assert body['error'].startswith(f'bar at ts {1900 * _NS} has no prediction')
    assert not (tmp_path / 'runs').exists()


@pytest.mark.asyncio
async def test_fractional_binary_rejected_before_launch(tmp_path: Path) -> None:
    arrow, conduit = _write_frames(tmp_path)
    path = conduit / 'time_15m/latest.arrow'
    frame = pl.read_ipc(path, memory_map=False)
    frame.with_columns(pl.col('probability').alias('prediction')).write_ipc(path)
    app = build_replay_app(arrow_dir=arrow, conduit_dir=conduit, work_root=tmp_path / 'runs')
    async with TestClient(TestServer(app)) as client:
        response = await client.post('/replay', json=_payload())
        body = await response.json()
    assert response.status == 400
    assert str(1000 * _NS) in body['error']
    assert not (tmp_path / 'runs').exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['exposure', 'barrier'])
async def test_signed_order_refused_before_launch(tmp_path: Path, failure: str) -> None:
    import json

    from nexus.strategy.trade_contract import contract_digest

    fixture = json.loads((Path(__file__).parent / 'fixtures/cash_spot_golden.json').read_bytes())
    contract = fixture['cases'][1]['contract']
    policy = contract['policy']
    if failure == 'exposure':
        policy['max_exposure'] = 0.4
        expected = 'target exceeds maximum exposure'
    else:
        policy['stop_loss_bps'] = None
        policy['stop_loss_bps_column'] = 'distance'
        for index, row in enumerate(contract['signal_rows']):
            row.update(__barrier_ready__=index > 0, distance=15.0 if index else None)
        expected = 'missing ready barrier data'
    series = 'time_1h'
    arrow = tmp_path / 'arrow'
    conduit = tmp_path / 'conduit'
    (arrow / series).mkdir(parents=True)
    (conduit / series).mkdir(parents=True)
    frame = pl.DataFrame(fixture['bars']).rename({'start_ns': 'ts'})
    frame.drop('target').write_ipc(arrow / series / 'latest.arrow')
    frame.select(
        'ts', pl.col('target').alias('prediction'),
        pl.lit(None, dtype=pl.Float64).alias('probability'),
        pl.lit(0, dtype=pl.Int8).alias('reason_code'),
    ).write_ipc(conduit / series / 'latest.arrow')
    entry = {
        'path': f'{series}/latest.arrow', 'prediction_mode': 'target_exposure',
        'trade_contract_digest': contract_digest(contract),
    }
    (conduit / series / 'trade_contract.json').write_text(json.dumps(contract))
    (conduit / 'serving_manifest.json').write_text(json.dumps({'version': 1, 'series': {series: entry}}))
    app = build_replay_app(arrow_dir=arrow, conduit_dir=conduit, work_root=tmp_path / 'runs')
    payload = {**_payload(), 'series': series, 'interval_seconds': 3600}
    async with TestClient(TestServer(app)) as client:
        response = await client.post('/replay', json=payload)
        body = await response.json()
    assert response.status == 400
    assert expected in body['error']
    assert not (tmp_path / 'runs').exists()

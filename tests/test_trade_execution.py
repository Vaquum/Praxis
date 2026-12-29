'''Compare cash-spot metrics with Limen 6.0.1 on Grid's real hourly BTC bars.

The first 16 hours of 2025 target the recorded maker ratio on rising bars
and zero otherwise. Limen ran four policies and a separate ten-bar window.
'''

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from praxis.metrics.trade_execution import trade_execution
from praxis.replay.replay_scenario import ReplayBar

_FIXTURE = json.loads((Path(__file__).parent / 'fixtures/cash_spot_golden.json').read_bytes())
_INTERVAL = 3600
_BARS = tuple(
    ReplayBar(
        ts_ns=row['start_ns'],
        settle=datetime.fromtimestamp(row['start_ns'] // 1_000_000_000 + _INTERVAL, UTC),
        open=row['open'], close=row['close'], high=row['high'], low=row['low'],
        prediction=row['target'], probability=None,
    )
    for row in _FIXTURE['bars']
)


@pytest.mark.parametrize('index', range(len(_FIXTURE['cases'])))
def test_trade_execution(index: int) -> None:
    case = _FIXTURE['cases'][index]
    actual = trade_execution(_BARS, _INTERVAL, case['contract'])
    assert actual == pytest.approx(case['metrics'], abs=1e-12, rel=1e-12)


def test_shorter_window() -> None:
    contract = _FIXTURE['cases'][0]['contract']
    actual = trade_execution(_BARS[2:12], _INTERVAL, contract)
    assert actual == pytest.approx(_FIXTURE['window_metrics'], abs=1e-12, rel=1e-12)


def test_missing_barrier_evidence() -> None:
    contract = _FIXTURE['cases'][1]['contract']
    with pytest.raises(ValueError, match='barrier OHLC'):
        trade_execution([replace(_BARS[0], high=None)], _INTERVAL, contract)


def test_report_uses_contract_equity() -> None:
    from decimal import Decimal

    from nexus.strategy.trade_contract import contract_digest

    from praxis.infrastructure.venue_adapter import SymbolFilters
    from praxis.replay.build_replay_report import build_replay_report
    from praxis.replay.replay_contract import ReplayContract
    from praxis.replay.replay_scenario import ReplayScenario

    case = _FIXTURE['cases'][0]
    contract = case['contract']
    product = contract['policy']['product']
    step = Decimal(str(product['quantity_step']))
    filters = SymbolFilters(
        symbol=product['instrument'], tick_size=Decimal('0.01'), lot_step=step,
        lot_min=step, lot_max=Decimal('9000'), min_notional=Decimal(str(product['min_notional'])),
    )
    scenario = ReplayScenario(
        account_id='replay-acc', series='time_1h', interval_seconds=_INTERVAL,
        symbol=filters.symbol, capital_pool=Decimal('20000'), filters=filters,
        strategy_source='', bars=_BARS,
        binding=ReplayContract('target_exposure', contract_digest(contract), contract),
    )
    _, result = build_replay_report(scenario, [])
    assert result.snapshot == pytest.approx(case['metrics'], abs=1e-12, rel=1e-12)

'''Reproduce Limen's cash-spot execution metrics on a replay window.'''

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

__all__ = ['trade_execution', 'validate_execution']

_NS = 1_000_000_000
_BPS = 10_000
_BARRIERS = ('take_profit_bps', 'stop_loss_bps')


if TYPE_CHECKING:
    from praxis.replay.replay_scenario import ReplayBar as _Bar


@dataclass(frozen=True)
class _Order:
    fraction: float
    ready: int
    take: float | None
    stop: float | None
    forced: bool = False


def _quantity(
    policy: dict[str, Any], equity: float, price: float, held: float, fraction: float
) -> float:

    '''
    Compute the affordable post-cost target in whole lots.

    Args:
        policy (dict[str, Any]): Resolved trade policy
        equity (float): Marked equity before costs
        price (float): Current execution reference price
        held (float): Current position size
        fraction (float): Post-cost equity target

    Returns:
        float: Rounded position size
    '''

    if not fraction:
        return 0.0
    slip = policy['slip_bps'] / _BPS
    fee = policy['fee_bps'] / _BPS
    step = float(policy['product']['quantity_step'])
    for sign in (1, -1):
        cost = price * (slip + (1 + sign * slip) * fee)
        denominator = price + fraction * cost * sign
        if denominator > 0:
            size = fraction * (equity + cost * sign * held) / denominator
            if (size - held) * sign >= 0:
                return math.floor(math.nextafter(size / step, math.inf)) * step
    raise ValueError('no affordable cash-spot target')


class _Account:
    def __init__(self, contract: dict[str, Any]) -> None:

        '''
        Create the account from the published initial equity.

        Args:
            contract (dict[str, Any]): Verified trade policy and initial equity
        '''

        self.policy = contract['policy']
        self.product = self.policy['product']
        self.cash = self.initial = float(contract['initial_conditions']['equity'])
        self.quantity = self.signal = self.fees = self.slip = 0.0
        self.peak = self.initial
        self.ending = self.initial
        self.drawdown = self.exposure = 0.0
        self.samples = self.completed = self.wins = 0
        self.entered = 0
        self.entry_equity = 0.0
        self.stop: float | None = None
        self.take: float | None = None
        self.pending: _Order | None = None
        self.latched = False
        self.timeout = self.policy.get('max_holding_seconds')
        self.dynamic = any(self.policy.get(k + '_column') for k in _BARRIERS)
        self.context = (
            {r['available_at_ns']: r for r in contract.get('signal_rows', [])}
            if self.dynamic
            else {}
        )

    def equity(self, price: float) -> float:

        '''
        Compute marked equity and check collateral.

        Args:
            price (float): Current execution reference price

        Returns:
            float: Cash plus the marked position value
        '''

        value = self.cash + self.quantity * price
        if (
            not math.isfinite(value)
            or value <= 0
            or value
            < self.product['maintenance_margin_fraction'] * self.quantity * price
        ):
            raise ValueError('cash-spot equity or margin breach')
        return value

    def order(self, value: float, when: int) -> None:

        '''
        Create a pending resize from a changed target.

        Args:
            value (float): Target exposure at settlement
            when (int): UTC event time in nanoseconds
        '''

        p = self.policy
        if not 0 <= value <= 1:
            raise ValueError(f'invalid cash-spot target at {when}')
        signal = 0.0 if value <= p['flat_threshold'] else value
        if not signal:
            self.latched = False
        if abs(signal - self.signal) <= p['signal_change_bps'] / _BPS and not (
            not signal and self.signal
        ):
            return
        self.signal = signal
        if self.latched or (self.pending and self.pending.forced):
            return
        fraction = p['notional_rate'] * signal
        if fraction > p['max_exposure']:
            raise ValueError('target exceeds maximum exposure')
        row = self.context.get(when, {})
        if (
            self.dynamic
            and fraction
            and not self.quantity
            and row.get('__barrier_ready__') is not True
        ):
            raise ValueError(f'missing ready barrier data at {when}')
        take, stop = (
            row[p[key + '_column']] if p.get(key + '_column') else p[key]
            for key in _BARRIERS
        )
        ready = when + round(p['execution_lag_seconds'] * _NS)
        self.pending = _Order(fraction, ready, take, stop)

    def fill(self, price: float, when: int) -> None:

        '''
        Compute the due fill and update the active episode.

        Args:
            price (float): Current execution reference price
            when (int): UTC event time in nanoseconds
        '''

        order = self.pending
        if order is None or when < order.ready:
            return
        self.pending = None
        equity = self.equity(price)
        size = _quantity(self.policy, equity, price, self.quantity, order.fraction)
        delta = size - self.quantity
        execution = price * (1 + math.copysign(self.policy['slip_bps'] / _BPS, delta))
        if not delta or (
            size and abs(delta) * execution < self.product['min_notional']
        ):
            return
        fee = abs(delta) * execution * self.policy['fee_bps'] / _BPS
        slippage = delta * (execution - price)
        after = equity - slippage - fee
        tolerance = math.ulp(equity) * 8
        if (
            after <= 0
            or self.product['initial_margin_fraction'] * size * price
            > after + tolerance
        ):
            raise ValueError('unaffordable cash-spot fill')
        if not self.quantity:
            self.entered = when
            self.entry_equity = equity
            self.take = execution * (1 + order.take / _BPS) if order.take else None
            self.stop = execution * (1 - order.stop / _BPS) if order.stop else None
        self.cash -= delta * execution + fee
        if self.cash < -tolerance:
            raise ValueError('cash-spot fill would require borrowing')
        self.quantity = size
        self.fees += fee
        self.slip += slippage
        if not size:
            self.completed += 1
            self.wins += int(self.cash > self.entry_equity)

    def exit(self, price: float, when: int) -> None:

        '''
        Create an immediate forced exit and latch reentry.

        Args:
            price (float): Current execution reference price
            when (int): UTC event time in nanoseconds
        '''

        self.latched = True
        self.pending = _Order(0, when, None, None, forced=True)
        self.fill(price, when)

    def barrier(self, bar: _Bar, when: int, *, opening: bool) -> None:

        '''
        Compute adverse gaps and stop-first barrier crossings.

        Args:
            bar (_Bar): Recorded price observation
            when (int): UTC event time in nanoseconds
            opening (bool): Whether only the opening price is available
        '''

        if not self.quantity or (self.take is None and self.stop is None):
            return
        if not opening and self.entered >= when:
            return
        if self.stop and bar.open <= self.stop:
            self.exit(bar.open, when)
        elif self.take and bar.open >= self.take:
            self.exit(self.take, when)
        elif not opening:
            if self.stop and bar.low is not None and bar.low <= self.stop:
                self.exit(self.stop, when)
            elif self.take and bar.high is not None and bar.high >= self.take:
                self.exit(self.take, when)

    def record(self, price: float, *, sample: bool) -> None:

        '''
        Compute drawdown and sample exposure at signal times.

        Args:
            price (float): Current execution reference price
            sample (bool): Whether this event includes a signal
        '''

        self.ending = self.equity(price)
        self.peak = max(self.peak, self.ending)
        self.drawdown = min(self.drawdown, self.ending / self.peak - 1)
        if sample:
            self.samples += 1
            self.exposure += self.quantity * price / self.ending

    def metrics(self) -> dict[str, float | None]:

        '''
        Compute execution metrics with terminal inventory marked.

        Returns:
            dict[str, float | None]: Limen cash-spot ledger metrics
        '''

        net = self.ending - self.initial
        return {
            'total_return': self.ending / self.initial - 1,
            'ending_equity': self.ending,
            'max_drawdown': self.drawdown,
            'net_pnl': net,
            'gross_pnl': net + self.fees + self.slip,
            'fees': self.fees,
            'slippage': self.slip,
            'funding_pnl': 0.0,
            'completed_trades': float(self.completed),
            'open_trades': float(self.quantity != 0),
            'episode_win_rate': self.wins / self.completed if self.completed else 0.0,
            'avg_absolute_exposure': self.exposure / self.samples
            if self.samples
            else 0.0,
        }


def _times(bar: _Bar, interval: int) -> tuple[int, int]:

    '''
    Compute the true bar interval in UTC nanoseconds.

    Args:
        bar (_Bar): Recorded price observation
        interval (int): Time bar width in seconds

    Returns:
        tuple[int, int]: Bar opening and settlement times
    '''

    if bar.start_ts_ns is not None:
        return bar.start_ts_ns, bar.ts_ns
    return bar.ts_ns, bar.ts_ns + interval * _NS


def _number(data: dict[str, Any], key: str) -> float:
    if not isinstance(data, dict):
        raise ValueError(f'missing input for {key}')
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{key} must be a finite number')
    return float(value)


def _validate_policy(policy: dict[str, Any]) -> None:
    product = policy['product']
    if _number(product, 'quantity_step') <= 0 or _number(product, 'min_notional') < 0:
        raise ValueError('invalid quantity step or minimum notional')
    maintenance = _number(product, 'maintenance_margin_fraction')
    if not 0 <= maintenance < _number(product, 'initial_margin_fraction') <= 1:
        raise ValueError('invalid margin fractions')
    for key in ('fee_bps', 'slip_bps', 'signal_change_bps', 'flat_threshold', 'execution_lag_seconds'):
        if _number(policy, key) < 0:
            raise ValueError(f'{key} must be nonnegative')
    if max(policy['signal_change_bps'], policy['slip_bps']) >= _BPS or policy['flat_threshold'] >= 1:
        raise ValueError('invalid signal or slippage threshold')
    for key in ('notional_rate', 'max_exposure'):
        if not 0 < _number(policy, key) <= 1:
            raise ValueError(f'{key} must be in (0, 1]')
    _number(policy, 'timer_phase_utc_seconds')
    for key in ('timer_interval_seconds', 'max_holding_seconds', 'max_price_gap_seconds'):
        if policy.get(key) is not None and _number(policy, key) <= 0:
            raise ValueError(f'{key} must be positive')
    columns: set[str] = set()
    for key in _BARRIERS:
        if policy[key] is not None and not 0 < _number(policy, key) < _BPS:
            raise ValueError(f'invalid {key}')
        column = policy.get(key + '_column')
        if column is not None:
            if (not isinstance(column, str) or not column.isidentifier()
                    or column.startswith('__') or column in columns or policy[key] is not None):
                raise ValueError(f'invalid barrier column for {key}')
            columns.add(column)


def _validate_evidence(
    bars: Sequence[_Bar], interval: int, contract: dict[str, Any]
) -> None:

    '''
    Compute whether the replay has the required execution evidence.

    Args:
        bars (Sequence[_Bar]): Settle-ordered observations in the requested window
        interval (int): Time bar width in seconds
        contract (dict[str, Any]): Verified trade policy and initial equity
    '''

    _validate_policy(contract['policy'])
    initial = contract['initial_conditions']
    if _number(initial, 'equity') <= 0 or _number(initial, 'quantity') != 0:
        raise ValueError('invalid cash-spot initial conditions')
    account = _Account(contract)
    policy = account.policy
    if (
        account.product['kind'] != 'cash_spot'
        or policy['rule_version'] != 'limen-trade-v1'
    ):
        raise ValueError('signed replay requires a limen-trade-v1 cash_spot contract')
    if (
        policy.get('prediction_mode') != 'target_exposure'
        or policy.get('funding') is not None
    ):
        raise ValueError('invalid cash-spot prediction or funding policy')
    if (
        policy['timer_interval_seconds'] is not None
        and round(policy['timer_interval_seconds'] * _NS) <= 0
    ):
        raise ValueError('invalid timer interval')
    if account.dynamic and len(account.context) != len(contract.get('signal_rows', [])):
        raise ValueError('duplicate barrier timestamp')
    gap = policy.get('max_price_gap_seconds')
    barriers = account.dynamic or any(policy.get(k) is not None for k in _BARRIERS)
    previous = None
    for bar in bars:
        start, end = _times(bar, interval)
        if start >= end or (previous is not None and previous > start):
            raise ValueError(f'invalid execution interval at ts {bar.ts_ns}')
        elapsed = start - previous if previous is not None else 0
        if gap and max(end - start, elapsed) > gap * _NS:
            raise ValueError(f'execution price gap at ts {bar.ts_ns}')
        previous = end
        if not all(math.isfinite(p) and p > 0 for p in (bar.open, bar.close)):
            raise ValueError(f'invalid price at ts {bar.ts_ns}')
        if barriers and (
            bar.low is None
            or bar.high is None
            or not (
                0
                < bar.low
                <= min(bar.open, bar.close)
                <= max(bar.open, bar.close)
                <= bar.high
                < math.inf
            )
        ):
            raise ValueError(f'missing or invalid barrier OHLC at ts {bar.ts_ns}')
        if account.dynamic and bar.has_signal:
            row = account.context.get(end, {})
            for key in _BARRIERS:
                column = policy.get(key + '_column')
                if column and (
                    column not in row
                    or not isinstance(row.get('__barrier_ready__'), bool)
                    or (row['__barrier_ready__'] and not 0 < _number(row, column) < _BPS)
                ):
                    raise ValueError(f'missing barrier data at ts {bar.ts_ns}')


def validate_execution(
    bars: Sequence[_Bar], interval: int, contract: dict[str, Any]
) -> None:

    '''
    Check order and fill constraints before starting a replay.

    Args:
        bars (Sequence[_Bar]): Observations in the requested window
        interval (int): Time bar width in seconds
        contract (dict[str, Any]): Verified trade policy and initial equity
    '''

    trade_execution(bars, interval, contract)


def trade_execution(
    bars: Sequence[_Bar], interval: int, contract: dict[str, Any]
) -> dict[str, float | None]:

    '''
    Compute cash-spot metrics in observation, timer and signal order.

    Args:
        bars (Sequence[_Bar]): Settle-ordered observations in the requested window
        interval (int): Time bar width in seconds
        contract (dict[str, Any]): Verified trade policy and initial equity

    Returns:
        dict[str, float | None]: Ledger metrics for the requested window
    '''

    _validate_evidence(bars, interval, contract)
    account = _Account(contract)
    period = round((account.policy['timer_interval_seconds'] or 0) * _NS)
    phase = round(account.policy['timer_phase_utc_seconds'] * _NS)
    previous: int | None = None
    for index, bar in enumerate(bars):
        start, end = _times(bar, interval)
        following = bars[index + 1] if index + 1 < len(bars) else None
        adjacent = following is not None and _times(following, interval)[0] == end
        if previous != start:
            account.barrier(bar, start, opening=True)
            _timeout(account, start, period, phase, signal=False)
            account.fill(bar.open, start)
            account.record(bar.open, sample=False)
        account.barrier(bar, end, opening=False)
        price = bar.close
        if adjacent and following is not None:
            account.barrier(following, end, opening=True)
            price = following.open
        _timeout(account, end, period, phase, signal=bar.has_signal)
        if bar.has_signal and bar.prediction is not None:
            account.order(bar.prediction, end)
        account.fill(price, end)
        account.record(price, sample=bar.has_signal)
        previous = end
    return account.metrics()


def _timeout(
    account: _Account, when: int, period: int, phase: int, *, signal: bool
) -> None:

    '''
    Compute the first eligible timeout at a timer or signal.

    Args:
        account (_Account): Cash and open episode state
        when (int): UTC event time in nanoseconds
        period (int): UTC timer interval in nanoseconds
        phase (int): UTC timer offset in nanoseconds
        signal (bool): Whether the clock includes a signal
    '''

    if not account.quantity or account.timeout is None:
        return
    due = account.entered + round(account.timeout * _NS)
    if period:
        due_tick = due + (phase - due) % period
        if due_tick <= when:
            account.pending = _Order(0, due_tick, None, None, forced=True)
            account.latched = True
    if signal and due <= when:
        account.pending = _Order(0, when, None, None, forced=True)
        account.latched = True

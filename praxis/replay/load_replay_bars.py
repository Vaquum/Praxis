'''Load replay bars from the mounted prediction and OHLCV frames.

A replay run over real history slices a `[start, end]` window out of the
projection frames Praxis already mounts read-only: the Conduit prediction
frame (the manifest path or legacy `<series>/latest.arrow`, containing
`ts, prediction, probability, reason_code`) and the control-plane OHLCV
frame (`<arrow>/<series>/latest.arrow`, `ts, open, close`, plus `start_ts`
for dollar series). The two are joined on the shared `ts`, signed replay keeps price-only
observations, and each surviving row becomes a `ReplayBar`.

Family is read from the OHLCV frame: a `start_ts` column means the series
is dollar (its `ts` is the settle and `start_ts` the open), otherwise it
is a time series (its `ts` is the open and the settle is
`ts + interval_seconds`).
'''

from __future__ import annotations

from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Literal

import polars as pl

from praxis.replay.replay_contract import ReplayContract, replay_contract
from praxis.replay.replay_scenario import ReplayBar

__all__ = ['load_replay_bars']

_LATEST_ARROW = 'latest.arrow'
_USABLE_REASON_CODE = 0
_DOLLAR_OPEN_COLUMN = 'start_ts'
_NS_PER_SECOND = 1_000_000_000


def load_replay_bars(
    *,
    arrow_dir: Path,
    conduit_dir: Path,
    series: str,
    interval_seconds: int,
    start: datetime,
    end: datetime,
    binding: ReplayContract | None = None,
) -> tuple[ReplayBar, ...]:
    '''Build settle-ordered ReplayBars for a series over `[start, end]`.

    Args:
        arrow_dir: Read-only mount holding per-series OHLCV frames.
        conduit_dir: Read-only mount holding per-series prediction frames.
        series: Series identifier, e.g. 'time_15m' or 'dollar_60M'.
        interval_seconds: Bar width for time series; ignored for dollar
            series, whose `ts` already carries the settle.
        start: Inclusive lower bound on a bar's settle (timezone-aware).
        binding: Verified series metadata when already loaded by the API.
        end: Inclusive upper bound on a bar's settle (timezone-aware).

    Returns:
        ReplayBars whose settle falls in `[start, end]`, ordered by `ts`.
    '''

    if start.tzinfo is None or end.tzinfo is None:
        msg = 'start and end must be timezone-aware'
        raise ValueError(msg)

    binding = binding or replay_contract(conduit_dir, series)
    ohlcv = pl.read_ipc(arrow_dir / series / _LATEST_ARROW, memory_map=True)
    path = conduit_dir / series / binding.frame_name
    if not path.is_file():
        raise ValueError(f'missing prediction file for {series!r}')
    predictions = pl.read_ipc(path, memory_map=True)

    is_dollar = _DOLLAR_OPEN_COLUMN in ohlcv.columns
    ohlcv_columns = ['ts', 'open', 'close']

    if binding.mode == 'target_exposure':
        ohlcv_columns.extend(key for key in ('high', 'low') if key in ohlcv.columns)
    if is_dollar:
        ohlcv_columns.append(_DOLLAR_OPEN_COLUMN)

    usable = predictions.filter(pl.col('reason_code') == _USABLE_REASON_CODE)
    how: Literal['full', 'inner'] = 'full' if binding.mode == 'target_exposure' else 'inner'
    joined = usable.join(ohlcv.select(ohlcv_columns), on='ts', how=how, coalesce=True).sort('ts')

    interval_ns = interval_seconds * _NS_PER_SECOND
    start_ns = int(start.timestamp() * _NS_PER_SECOND)
    end_ns = int(end.timestamp() * _NS_PER_SECOND)

    bars: list[ReplayBar] = []

    for row in joined.iter_rows(named=True):
        ts_ns = int(row['ts'])
        settle_ns = ts_ns if is_dollar else ts_ns + interval_ns

        if settle_ns < start_ns or settle_ns > end_ns:
            continue

        if row['open'] is None or row['close'] is None:
            raise ValueError(f'missing execution prices at ts {ts_ns}')
        settle_seconds, settle_nanos = divmod(settle_ns, _NS_PER_SECOND)

        bars.append(
            ReplayBar(
                ts_ns=ts_ns,
                settle=(
                    datetime.fromtimestamp(settle_seconds, tz=UTC)
                    + timedelta(microseconds=settle_nanos // 1000)
                ),
                open=float(row['open']),
                close=float(row['close']),
                prediction=binding.prediction(row['prediction'], ts_ns),
                has_signal=row['reason_code'] == _USABLE_REASON_CODE,
                high=row.get('high'),
                low=row.get('low'),
                probability=None if row['probability'] is None else float(row['probability']),
                start_ts_ns=int(row[_DOLLAR_OPEN_COLUMN]) if is_dollar else None,
            ),
        )

    return tuple(bars)

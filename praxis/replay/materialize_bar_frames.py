'''Write the Conduit/Arrow frames a replay step exposes to PredictLoop.

A replay run reproduces what Furnace and the control plane publish live:
per bar it writes the OHLCV frame, the prediction frame, and the serving
manifest into the run's conduit/arrow directories, then advances the
clock and calls `PredictLoop.tick_once`. `PredictLoop` reads these exact
artifacts (serving manifest -> prediction frame max-ts usable row ->
OHLCV close joined on `ts`), so materializing them is the whole data
contract a replay must satisfy.

Rows are cumulative: callers pass every bar up to and including the
current one, so `PredictLoop._latest_usable_row` selects the current bar
as the max-ts row and the OHLCV `ts` join and mark-price reads resolve.
'''

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import polars as pl

from praxis.replay.replay_contract import BINARY, ReplayContract

__all__ = ['materialize_bar_frames', 'publish_binding']

_MANIFEST_NAME = 'serving_manifest.json'
_LATEST_ARROW = 'latest.arrow'
_PREDICTIONS_ARROW = 'predictions.arrow'
_USABLE_REASON_CODE = 0


def materialize_bar_frames(
    *,
    conduit_dir: Path,
    arrow_dir: Path,
    series: str,
    generated_at: datetime,
    ohlcv_rows: list[tuple[int, float, float]],
    prediction_rows: list[tuple[int, int | float | None, float | None]],
    binding: ReplayContract = BINARY,
    start_ts: list[int] | None = None,
) -> None:
    '''Write the OHLCV frame, prediction frame, and serving manifest.

    Args:
        conduit_dir: Run-local mount for the serving manifest and the
            per-series prediction frame.
        arrow_dir: Run-local mount for the per-series OHLCV frame.
        series: Series identifier, e.g. 'time_15m'.
        generated_at: Manifest freshness stamp; set to the current bar's
            settle so PredictLoop's staleness gate passes against the
            replay clock.
        ohlcv_rows: Cumulative `(ts_ns, open, close)` rows up to the
            current bar.
        prediction_rows: Cumulative `(ts_ns, prediction, probability)`
            rows up to the current bar; every row is marked usable, and a
            None prediction or probability is written as a null.
        binding: Mode and verified contract to publish for Nexus.
        start_ts: Cumulative dollar-bar open `ts` values, aligned with
            `ohlcv_rows`. When provided the OHLCV frame carries a
            `start_ts` column, which marks the series as dollar-family
            (its `ts` is the settle); omit for time bars.
    '''

    series_arrow_dir = arrow_dir / series
    series_arrow_dir.mkdir(parents=True, exist_ok=True)

    ohlcv_columns: dict[str, list[int] | list[float]] = {
        'ts': [ts for ts, _, _ in ohlcv_rows],
        'open': [open_ for _, open_, _ in ohlcv_rows],
        'close': [close for _, _, close in ohlcv_rows],
    }
    ohlcv_schema: dict[str, type[pl.DataType] | pl.DataType] = {
        'ts': pl.Int64,
        'open': pl.Float64,
        'close': pl.Float64,
    }

    if start_ts is not None:
        ohlcv_columns['start_ts'] = start_ts
        ohlcv_schema['start_ts'] = pl.Int64

    pl.DataFrame(ohlcv_columns, schema=ohlcv_schema).write_ipc(
        series_arrow_dir / _LATEST_ARROW,
    )

    series_conduit_dir = conduit_dir / series
    series_conduit_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            'ts': [ts for ts, _, _ in prediction_rows],
            'prediction': [prediction for _, prediction, _ in prediction_rows],
            'probability': [probability for _, _, probability in prediction_rows],
            'reason_code': [_USABLE_REASON_CODE] * len(prediction_rows),
        },
        schema={
            'ts': pl.Int64,
            'prediction': pl.Float64,
            'probability': pl.Float64,
            'reason_code': pl.Int8,
        },
    ).write_ipc(series_conduit_dir / _PREDICTIONS_ARROW)

    publish_binding(conduit_dir, series, generated_at, binding)


def publish_binding(
    conduit_dir: Path, series: str, generated_at: datetime, binding: ReplayContract,
) -> None:

    '''
    Create the serving manifest after publishing the verified contract.

    Args:
        conduit_dir (Path): Private replay output folder
        series (str): Replayed series name
        generated_at (datetime): Replay clock timestamp
        binding (ReplayContract): Series publication validated at admission
    '''

    manifest_path = conduit_dir / _MANIFEST_NAME
    if binding.contract is not None:
        path = conduit_dir / series / 'trade_contract.json'
        previous = json.loads(manifest_path.read_bytes()) if manifest_path.is_file() else {}
        entry = previous.get('series', {}).get(series, {})
        if not path.is_file() or entry.get('trade_contract_digest') != binding.digest:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(binding.contract, allow_nan=False))
    manifest = {
        'version': 1,
        'generated_at': generated_at.isoformat(),
        'series': {series: {
            'path': f'{series}/{_PREDICTIONS_ARROW}',
            'prediction_mode': binding.mode,
            'trade_contract_digest': binding.digest,
        }},
    }
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8')

'''Read and verify one series before starting its replay.'''

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nexus.strategy.trade_contract import contract_product_kind, load_trade_contract


__all__ = ['BINARY', 'ReplayContract', 'replay_contract']


@dataclass(frozen=True)
class ReplayContract:
    '''Keep the mode, digest and verified contract together across replay steps.'''

    mode: str = 'binary'
    digest: str | None = None
    contract: dict[str, Any] | None = None
    frame_name: str = field(default='latest.arrow', compare=False)

    def prediction(self, value: float | None, ts: int) -> int | float | None:

        '''
        Compute the validated prediction in the series mode.

        Args:
            value (float | None): Published prediction
            ts (int): Bar timestamp in UTC nanoseconds

        Returns:
            int | float | None: Binary decision, target exposure or missing value
        '''

        if value is None:
            return None
        if self.mode == 'binary':
            if value not in (0, 1):
                raise ValueError(f'non-binary prediction {value!r} at ts {ts}')
            return int(value)
        lower = 0 if contract_product_kind(self.contract or {}) == 'cash_spot' else -1
        if not math.isfinite(value) or not lower <= value <= 1:
            raise ValueError(f'target exposure {value!r} out of bounds at ts {ts}')
        return float(value)


def replay_contract(root: Path, series: str) -> ReplayContract:

    '''
    Create the series binding from the serving manifest.

    Args:
        root (Path): Mounted prediction directory
        series (str): Series named by the replay request

    Returns:
        ReplayContract: Validated series binding for Nexus and the parity report
    '''

    if not series or Path(series).name != series or series == '..':
        raise ValueError('invalid replay series')
    try:
        manifest = json.loads((root / 'serving_manifest.json').read_bytes())
    except FileNotFoundError:
        return ReplayContract()
    entries = manifest.get('series') if isinstance(manifest, dict) else None
    entry = entries.get(series) if isinstance(entries, dict) else None
    if not isinstance(entry, dict):
        raise ValueError(f'serving manifest does not list {series!r}')
    version = manifest.get('version', 1)
    if type(version) is not int or version != 1:
        raise ValueError('unsupported serving manifest version')
    path = entry.get('path')
    if path not in (f'{series}/latest.arrow', f'{series}/predictions.arrow'):
        raise ValueError(f'invalid prediction path for {series!r}')
    frame_name = Path(path).name
    mode = entry.get('prediction_mode', 'binary')
    digest = entry.get('trade_contract_digest')
    if mode not in ('binary', 'target_exposure'):
        raise ValueError(f'unknown prediction mode for {series!r}')
    if mode == 'binary' and digest is None:
        return ReplayContract(frame_name=frame_name)
    if not isinstance(digest, str) or not digest:
        raise ValueError(f'missing trade contract digest for {series!r}')
    try:
        contract = load_trade_contract(root, series, digest)
    except OSError as exc:
        raise ValueError(f'cannot read trade contract for {series!r}') from exc
    if contract['policy'].get('prediction_mode', mode) != mode:
        raise ValueError('trade contract and manifest prediction modes differ')
    return ReplayContract(mode, digest, contract, frame_name)


BINARY = ReplayContract()

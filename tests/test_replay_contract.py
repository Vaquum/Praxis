'''Validate replay against a contract exported by Limen on BTC hourly bars.'''

import json
from pathlib import Path

import pytest
from nexus.strategy.trade_contract import contract_digest

from praxis.replay.replay_contract import BINARY, replay_contract


def test_manifest_admission(tmp_path: Path) -> None:
    fixture = json.loads((Path(__file__).parent / 'fixtures/cash_spot_golden.json').read_bytes())
    case = fixture['cases'][0]
    contract = case['contract']
    series = 'hour'
    assert replay_contract(tmp_path, series) == BINARY
    manifest = tmp_path / 'serving_manifest.json'
    manifest.write_text(json.dumps({'series': {}}))
    with pytest.raises(ValueError, match='does not list'):
        replay_contract(tmp_path, series)
    entry = {'path': f'{series}/latest.arrow', 'prediction_mode': 'target_exposure', 'trade_contract_digest': contract_digest(contract)}
    manifest.write_text(json.dumps({'series': {series: entry}}))
    path = tmp_path / series / 'trade_contract.json'
    path.parent.mkdir()
    with pytest.raises(ValueError, match='cannot read'):
        replay_contract(tmp_path, series)
    path.write_text('{}')
    with pytest.raises(ValueError, match='digest'):
        replay_contract(tmp_path, series)
    path.write_text(json.dumps(contract))
    binding = replay_contract(tmp_path, series)
    bar = next(row for row in fixture['bars'] if 0 < row['target'] < 1)
    assert binding.prediction(bar['target'], bar['start_ns']) == bar['target']
    with pytest.raises(ValueError, match='bounds'):
        binding.prediction(-bar['target'], bar['start_ns'])


@pytest.mark.parametrize(('version', 'path'), [(2, 'hour/latest.arrow'), (1, 'day/latest.arrow'), (1, '../latest.arrow')])
def test_refuse_unknown_frame(tmp_path: Path, version: int, path: str) -> None:
    manifest = {'version': version, 'series': {'hour': {'path': path}}}
    (tmp_path / 'serving_manifest.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match=r'version|path'):
        replay_contract(tmp_path, 'hour')

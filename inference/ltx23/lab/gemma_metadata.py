"""Read-only Gemma shard compatibility check. This does not instantiate a model."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import struct


MAX_HEADER = 2 * 2**20
INDEX = 'model.safetensors.index.json'
WEIGHT_EXTENT = 'model-*-of-*.safetensors'
SHARD_NAME = re.compile(r'model-([0-9]{5})-of-([0-9]{5})\.safetensors').fullmatch


def unique_object(pairs):
    result = {}
    for key, val in pairs:
        if key in result:
            raise ValueError('duplicate key in model metadata')
        result[key] = val
    return result


def json_bytes(data):
    return json.loads(data, object_pairs_hook=unique_object)


def parse_header(path: Path, *, header_sample=False):
    with path.open('rb') as src:
        view = src.read(8)
        if len(view) != 8:
            raise ValueError('incomplete safetensors preamble')
        count = struct.unpack('<Q', view)[0]
        if not 2 <= count <= MAX_HEADER:
            raise ValueError('safetensors header exceeds metadata budget')
        view = src.read(count)
        if len(view) != count:
            raise ValueError('incomplete safetensors header')
    info = json_bytes(view)
    if not isinstance(info, dict):
        raise ValueError('safetensors header is not an object')
    info.pop('__metadata__', None)
    extents = []
    descriptors = {}
    for key, item in info.items():
        dtype, shape, offsets = item['dtype'], item['shape'], item['data_offsets']
        width = {'BF16': 2, 'U8': 1}.get(dtype)
        if (width is None or not isinstance(shape, list) or len(shape) > 8 or
                any(type(value) is not int or value < 0 for value in shape) or
                not isinstance(offsets, list) or len(offsets) != 2 or
                any(type(value) is not int or value < 0 for value in offsets)):
            raise ValueError('unsupported dtype or invalid tensor metadata')
        begin, end = offsets
        if end - begin != math.prod(shape) * width:
            raise ValueError('tensor range disagrees with dtype and shape')
        extents.append((begin, end))
        descriptors[key] = (dtype, tuple(shape))
    cursor = 0
    for start, end in sorted(extents):
        if start != cursor:
            raise ValueError('tensor extents overlap or leave a gap')
        cursor = end
    if not header_sample and 8 + count + cursor != path.stat().st_size:
        raise ValueError('tensor extents disagree with local shard length')
    return descriptors


def repo_path(repo: Path, path: Path):
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(repo) or not resolved.is_file():
        raise ValueError('cache entry is not a file in the same model repository')
    return resolved


def normalize_key(key: str):
    for prefix in ('language_model.', 'vision_tower.'):
        if key.startswith(prefix):
            return key.removeprefix(prefix)
    return key


def audit(snapshot: Path, reference_header: Path):
    snapshot = snapshot.resolve(strict=True)
    if snapshot.parent.name != 'snapshots':
        raise ValueError('expected the pinned HF snapshots directory layout')
    repo = snapshot.parent.parent
    index_path = repo_path(repo, snapshot / INDEX)
    with index_path.open('rb') as file:
        data = file.read(MAX_HEADER + 1)
    if len(data) > MAX_HEADER:
        raise ValueError('shard index exceeds metadata budget')
    index = json_bytes(data)['weight_map']
    if not isinstance(index, dict) or not index:
        raise ValueError('empty weight map')
    catalog = {}
    for key, leaf in index.items():
        if not isinstance(leaf, str) or SHARD_NAME(leaf) is None:
            raise ValueError('invalid shard name')
        catalog.setdefault(leaf, set()).add(key)
    numbered = sorted((int(SHARD_NAME(name)[1]), int(SHARD_NAME(name)[2])) for name in catalog)
    if numbered != [(i, len(catalog)) for i in range(1, len(catalog) + 1)]:
        raise ValueError('shard set is incomplete or incorrectly numbered')
    if {p.name for p in snapshot.glob(WEIGHT_EXTENT)} != catalog.keys():
        raise ValueError('snapshot and index have different shard sets')
    normalized = {}
    for leaf, expected in catalog.items():
        header = parse_header(repo_path(repo, snapshot / leaf))
        if header.keys() != expected:
            raise ValueError('shard header differs from index')
        for key, descriptor in header.items():
            new = normalize_key(key)
            if new in normalized or descriptor[0] != 'BF16':
                raise ValueError('non-BF16 tensor or duplicate normalized key')
            normalized[new] = descriptor
    pinned = parse_header(reference_header, header_sample=True)
    tokenizer_state = pinned.pop('spiece_model', None)
    if normalized != pinned:
        raise ValueError('normalized cache weights and reference metadata differ')
    if tokenizer_state is None or tokenizer_state[0] != 'U8' or len(tokenizer_state[1]) != 1:
        raise ValueError('reference does not include the expected tokenizer tensor')
    tok_path = repo_path(repo, snapshot / 'tokenizer.model')
    return {'status': 'metadata-match-only', 'weights': len(normalized), 'shards': len(catalog),
            'local_tokenizer_bytes': tok_path.stat().st_size, 'reference_tokenizer_bytes': tokenizer_state[1][0]}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('snapshot', type=Path, help='locally installed cache revision directory, pinned by operator')
    p.add_argument('reference_header', type=Path, help='saved header-only range from the separately pinned Comfy package')
    args = p.parse_args()
    print(json.dumps(audit(args.snapshot, args.reference_header), sort_keys=True))


if __name__ == '__main__':
    main()

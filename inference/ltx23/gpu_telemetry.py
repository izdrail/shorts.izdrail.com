"""Read/write one fresh XPU sample without starting a device context in the HTTP service."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time


MAX_AGE_SECONDS = 15


def write_sample(path: Path, data: dict):
    # Only the admitted child writes this file in its private job directory.
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data | {'sampled_at': time.time()}))
    os.replace(tmp, path)


def read_status(job_id: str | None, work: Path, *, now=time.time):
    if not job_id:
        return {'backend': 'intel-xpu', 'state': 'idle', 'gpu_sample': None}
    try:
        data = json.loads((work / job_id / 'gpu-sample.json').read_text())
        age = round(now() - float(data['sampled_at']), 2)
        if not isinstance(data, dict) or data.get('backend') != 'intel-xpu' or not 0 <= age <= MAX_AGE_SECONDS:
            raise ValueError('stale or unexpected sample')
        fields = ('device_name', 'free_bytes', 'total_bytes', 'torch_allocated_bytes', 'torch_peak_reserved_bytes', 'stage')
        return {'backend':'intel-xpu', 'state':'active', 'sample_age_seconds':age,
                'gpu_sample': {key: data[key] for key in fields}}
    except (OSError, ValueError, TypeError, KeyError):
        return {'backend':'intel-xpu', 'state':'active', 'gpu_sample':None}

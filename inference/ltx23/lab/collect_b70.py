"""Read-only host telemetry sampler for a single allocated B70 lab run.

Device metrics include other clients of the card. Per-process DRM counters are
reported separately, never guessed from device-wide utilization or PCIe rates.
"""
from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess
import time


BDF = '0000:0b:00.0'
SYS = Path('/sys/bus/pci/devices') / BDF
SMI = '/usr/bin/xpu-smi'


def get(data, *keys):
    try:
        for k in keys:
            data = data[k]
        return data if type(data) in (int, float) else None
    except (KeyError, TypeError):
        return None


def scope(pid):
    p = Path('/proc') / str(pid)
    stat = (p/'stat').read_text().rsplit(')',1)[1].split()
    ticks = int(stat[11]) + int(stat[12])
    start = int(stat[19])
    result = {'pid': pid, 'start_ticks': start, 'cpu_seconds_total': ticks/os.sysconf('SC_CLK_TCK')}
    drm = []
    for fd in (p/'fdinfo').iterdir():
        with suppress(FileNotFoundError, PermissionError):
            s=fd.read_text()
            if f'drm-pdev:\t{BDF}' in s:
                count={}
                for line in s.splitlines():
                    name, _, value=line.partition(':')
                    if name in {'drm-resident-vram0','drm-resident-gtt','drm-cycles-ccs','drm-total-cycles-ccs','drm-client-id'}:
                        count[name]=value.strip()
                drm.append(count)
    result['drm_clients'] = drm
    return result


def sample(pid):
    result = {'unix_seconds': time.time(), 'pci_bdf': BDF}
    result['process'] = scope(pid)
    try:
        proc = subprocess.run([SMI,'stats','-d',BDF,'-j'], text=True, capture_output=True, check=True, timeout=6)
        data = json.loads(proc.stdout)
        if data.get('pci_bdf') != BDF:
            raise ValueError('different GPU reported')
        result['device_scope'] = 'whole-device-includes-other-clients'
        result['device_window_seconds'] = get(data,'timestamps','elapsed_seconds')
        result['compute_percent'] = get(data,'utilization','compute_percent','tile_0')
        result['memory_used_mib'] = get(data,'memory','used_mib','tile_0','current')
        result['device_pcie_read_kbps'] = get(data,'pcie','read_kbps','current')
        result['device_pcie_write_kbps'] = get(data,'pcie','write_kbps','current')
    except (OSError, ValueError, subprocess.SubprocessError) as ex:
        result['device_sample_error'] = type(ex).__name__
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--pid', type=int, required=True)
    p.add_argument('--interval', type=float, default=3)
    p.add_argument('--seconds', type=int, default=900)
    args = p.parse_args()
    if not (args.pid > 1 and 2 <= args.interval <= 30 and 3 <= args.seconds <= 3600):
        p.error('invalid sample budget')
    if (SYS/'vendor').read_text().strip() != '0x8086' or (SYS/'device').read_text().strip() != '0xe223':
        raise SystemExit('expected exact Arc Pro B70')
    deadline = time.monotonic()+args.seconds
    identity=scope(args.pid)['start_ticks']
    while time.monotonic() < deadline:
        start=time.monotonic()
        try:
            d=sample(args.pid)
        except (FileNotFoundError, ProcessLookupError):
            break
        if d['process']['start_ticks'] != identity:
            raise SystemExit('PID was reused; refusing an ambiguous sample')
        print(json.dumps(d),flush=True)
        time.sleep(max(0,args.interval-(time.monotonic()-start)))


if __name__ == '__main__':
    main()

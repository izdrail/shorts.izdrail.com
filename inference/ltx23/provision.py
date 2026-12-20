"""Explicit connected installation and independent offline asset verification."""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import quote


RESERVE = 20 * 2**30
RUNWAY = 128 * 2**20  # leave room for in-flight writes between free-space observations
MANIFEST = Path(__file__).with_name('assets.json')


def locations(root, args, rows):
    def folder(row):
        rel = row['path']
        return row.get('folder') or ('diffusion_models' if rel.startswith('distilled-1.1/')
                                     else 'vae' if rel.startswith('vae/') else 'text_encoders')

    overrides = {'checkpoints': args.checkpoint_dir, 'text_encoders': args.text_encoder_dir,
                 'latent_upscale_models': args.upscaler_dir}
    for row in rows:
        category = folder(row)
        destination = (overrides.get(category) or root / category).resolve()
        yield destination / Path(row['path']).name, row


def check_disk(items):
    """Refuse all downloads up front if any target filesystem cannot keep its reserve."""
    missing = defaultdict(int)
    for path, meta in items:
        if path.exists():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        missing[path.parent.stat().st_dev] += meta['bytes']
    for path, _meta in items:
        if path.parent.is_dir() and (size := missing.get(path.parent.stat().st_dev, 0)):
            if shutil.disk_usage(path.parent).free < size + RESERVE:
                raise RuntimeError(f'download set would leave less than 20 GiB free on the filesystem of {path.parent}')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('destination', type=Path)
    p.add_argument('--verify-only', action='store_true', help='read cached local files only; no curl or writes')
    p.add_argument('--profile', choices=('preview', 'native-bf16'), default='preview',
                   help='preview preserves the already deployed format; native-bf16 never accepts GGUF/INT4')
    p.add_argument('--checkpoint-dir', type=Path, help='native checkpoints directory on a separately budgeted local filesystem')
    p.add_argument('--text-encoder-dir', type=Path, help='text encoders directory on a separately budgeted local filesystem')
    p.add_argument('--upscaler-dir', type=Path, help='latent upscaler directory on a separately budgeted local filesystem')
    p.add_argument('--include-upscaler', action='store_true', help='stage the exact optional native latent upscaler for qualification')
    p.add_argument('--checkpoint-only', action='store_true', help='stage or verify only the native transformer; does not qualify the full cache')
    p.add_argument('--download-timeout', default=7200, type=int, help='per-file download deadline in seconds')
    args = p.parse_args()
    if args.include_upscaler and args.profile != 'native-bf16':
        p.error('--include-upscaler requires --profile native-bf16')
    if args.checkpoint_only and (args.profile != 'native-bf16' or args.include_upscaler):
        p.error('--checkpoint-only requires --profile native-bf16 and excludes --include-upscaler')
    if not 30 <= args.download_timeout <= 14400:
        p.error('--download-timeout must be 30–14400 seconds')
    groups = {'first-smoke-candidate' if args.profile == 'preview' else 'native-bf16'}
    if args.include_upscaler:
        groups.add('native-upscaler')
    rows = [m for m in json.loads(MANIFEST.read_text())['assets'] if m['profile'] in groups]
    if args.checkpoint_only:
        rows = [m for m in rows if m.get('folder') == 'checkpoints']
    items = list(locations(args.destination.resolve(), args, rows))
    if not items:
        raise RuntimeError('selected manifest asset set is empty')
    if not args.verify_only:
        check_disk(items)
    for dst, m in items:
        if dst.exists() or args.verify_only:
            verify(dst, m)
        else:
            stage(dst, m, args.download_timeout)
        print(f'Verified {dst.name}', flush=True)


def stage(dst, meta, timeout):
    if shutil.disk_usage(dst.parent).free < meta['bytes'] + RESERVE + RUNWAY:
        raise RuntimeError(f'download would not preserve the 20 GiB reserve and write runway on {dst.parent}')
    tmp = dst.with_suffix(dst.suffix + '.download')
    url = f'https://huggingface.co/{meta["repository"]}/resolve/{meta["revision"]}/{quote(meta["path"])}?download=true'
    with tmp.open('xb'):
        pass
    try:
        with subprocess.Popen(['curl', '--fail', '--location', '--proto', '=https', '--proto-redir', '=https',
                               '--connect-timeout', '10', '--max-time', str(timeout), '--max-filesize', str(meta['bytes']),
                               '--limit-rate', '100M', '--silent', '--show-error', '--output', str(tmp), url]) as transfer:
            try:
                while transfer.poll() is None:
                    if shutil.disk_usage(dst.parent).free < RESERVE + RUNWAY:
                        raise RuntimeError('download stopped because the filesystem approached the 20 GiB reserve')
                    time.sleep(0.5)
                if transfer.returncode:
                    raise RuntimeError(f'download failed with curl exit {transfer.returncode}')
            finally:
                if transfer.poll() is None:
                    transfer.kill()
        verify(tmp, meta)
        if shutil.disk_usage(dst.parent).free < RESERVE:
            raise RuntimeError('filesystem fell below 20 GiB during verification')
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def verify(path, meta):
    if not path.is_file() or path.stat().st_size != meta['bytes']:
        raise RuntimeError(f'wrong file length or missing: {path}')
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(8 * 2**20), b''):
            digest.update(block)
    if digest.hexdigest() != meta['expected_sha256']:
        raise RuntimeError(f'SHA-256 mismatch: {path}')


if __name__ == '__main__':
    main()

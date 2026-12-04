#!/usr/bin/env python3
"""Collect bounded fixture process logs for the existing encrypted CI artifact.

These are diagnostics, never recovery input. Do not export keys, WALs,
snapshots, source trees or credentials. Run before the build tempdir cleanup.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fault_results', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    root = args.fault_results.resolve(strict=True) / 'process-evidence-live-poison'
    if not root.is_dir() or root.is_symlink():
        return
    if not args.output.is_absolute() or args.output.exists():
        parser.error('Choose a new absolute diagnostic directory')
    os.umask(0o077)
    args.output.mkdir(parents=True)
    names = {'supervisor-events.txt', 'voter-states-before-cleanup.txt',
             'a-unaffected-restart-ack.txt', 'unaffected-restart-physical-proof.txt',
             'final-manifest.txt', 'final-manifest.stat',
             'final-partition-revisions.txt', 'final-partition-revisions.stat'}
    scenarios = sorted((p for p in root.iterdir() if p.is_dir() and not p.is_symlink()),
                       key=lambda p: (p.name != 'node-lease-expiry', p.name))
    budget, rows = 64 * 1024 * 1024, []
    for scenario in scenarios[:32]:
        for path in sorted(scenario.iterdir()):
            if path.name not in names and path.suffix not in ('.log', '.actual-role-proof'):
                continue
            if path.is_symlink() or not path.is_file() or budget <= 0:
                continue
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode):
                    continue
                length = min(info.st_size, 2 * 1024 * 1024, budget)
                source.seek(info.st_size - length)
                data = source.read(length)
            target = args.output / scenario.name / path.name
            target.parent.mkdir(exist_ok=True)
            with target.open('xb') as saved:
                saved.write(data)
            budget -= len(data)
            rows.append(dict(path=str(path.relative_to(root)), source_size=info.st_size,
                             saved_tail_bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
    (args.output / 'manifest.json').write_text(json.dumps(dict(
        scope='BOUNDED_FIXTURE_LOGS_NOT_RECOVERY_AUTHORITY', files=rows), indent=2) + '\n')
    print('Common fixture diagnostic files:', len(rows), 'bytes:', 64 * 1024 * 1024 - budget)


if __name__ == '__main__':
    main()

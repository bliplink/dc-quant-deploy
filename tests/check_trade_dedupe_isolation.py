#!/usr/bin/env python3
"""Run the Trade business isolation invariant against exported immutable classes."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--classes', required=True, type=Path)
    parser.add_argument('--lib', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--java-home', type=Path,
                        help='Explicit JDK for Linux CI; defaults to the original Mac JDK 8')
    args = parser.parse_args()
    classes, libraries = args.classes.resolve(strict=True), args.lib.resolve(strict=True)
    dedupe = classes / 'com/app/dc/service/order/ExecutionDeduplicator.class'
    if not classes.is_dir() or not libraries.is_dir() or not dedupe.is_file():
        parser.error('Expected exported Trade classes and dependency directory')
    if not args.output.is_absolute() or args.output.exists():
        parser.error('Preserve earlier evidence; choose a new absolute output directory')
    java = (args.java_home.resolve(strict=True) if args.java_home else
            Path(subprocess.check_output(['/usr/libexec/java_home', '-v', '1.8'], text=True).strip()))
    if not all((java / 'bin' / name).is_file() and os.access(java / 'bin' / name, os.X_OK)
               for name in ('java', 'javac')):
        parser.error('The selected JDK must provide executable java and javac')
    source = Path(__file__).resolve().parent / 'fixtures/async-rpo/T554TradeDedupeIsolation.java'
    os.umask(0o077)
    args.output.mkdir()
    classpath = os.pathsep.join([str(classes), str(libraries / '*')])
    before = sha(dedupe)
    with (args.output / 'compile.log').open('x') as log:
        subprocess.run([str(java / 'bin/javac'), '-cp', classpath, '-d', str(args.output), str(source)],
                       stdout=log, stderr=subprocess.STDOUT, check=True, timeout=60)
    with (args.output / 'result.log').open('x') as log:
        run = subprocess.run([str(java / 'bin/java'), '-Xmx128m', '-cp',
                              str(args.output) + os.pathsep + classpath, 'T554TradeDedupeIsolation'],
                             stdout=log, stderr=subprocess.STDOUT, timeout=60)
    result = (args.output / 'result.log').read_text()
    if before != sha(dedupe):
        raise RuntimeError('Exported class changed during the invariant check')
    passed = run.returncode == 0 and result.splitlines()[-1:] == ['status=PASS']
    proof = dict(status='PASS' if passed else 'NO_GO',
                 scope='OFFLINE_BUSINESS_INVARIANT_NOT_RECOVERY_AUTHORITY',
                 at=datetime.now(timezone.utc).isoformat(), application_mutations=False,
                 fixture_sha256=sha(source), execution_deduplicator_class_sha256=before,
                 java_exit_code=run.returncode, result_sha256=sha(args.output / 'result.log'))
    (args.output / 'proof.json').write_text(json.dumps(proof, indent=2) + '\n')
    print(result, end='')
    print(args.output / 'proof.json')
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())

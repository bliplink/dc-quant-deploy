#!/usr/bin/env python3
"""Install the existing snapshot archiver on this local Linux/Colima Docker host."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]

# Sent to the local Docker host, not to an application container. No credentials
# are copied: the existing ZooKeeper CLI performs read-only readiness checks.
HOST_PREFLIGHT = r'''
import json, os, pathlib, subprocess, sys, tempfile
p = json.load(sys.stdin)
volume = pathlib.Path(p['volumePath'])
if not volume.is_dir() or volume.resolve() != volume:
    raise SystemExit('Docker volume is not on this local host')
subprocess.run(['systemctl', 'is-system-running'], stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL)  # degraded hosts can still run timers
if not pathlib.Path('/run/systemd/system').is_dir():
    raise SystemExit('Snapshot archive needs the local systemd host')
'''
HOST_INSTALL = HOST_PREFLIGHT + r'''
for name, content in p['files'].items():
    target = pathlib.Path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise SystemExit('Refusing symlink in archive installation')
    if target.exists() and target.read_text() == content:
        continue
    fd, tmp = tempfile.mkstemp(prefix='.archive-install-', dir=target.parent)
    try:
        with os.fdopen(fd, 'w') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
unit = 'opentradingcore-snapshot-archive@' + p['volume']
subprocess.run(['systemctl', 'daemon-reload'], check=True)
subprocess.run(['systemctl', 'enable', '--now', unit + '.timer'], check=True)
subprocess.run(['systemctl', 'start', unit + '.service'], check=True)
subprocess.run(['systemctl', 'is-enabled', '--quiet', unit + '.timer'], check=True)
subprocess.run(['systemctl', 'is-active', '--quiet', unit + '.timer'], check=True)
result = subprocess.check_output(['systemctl', 'show', unit + '.service',
    '--property=Result', '--value'], text=True).strip()
if result != 'success': raise SystemExit('Initial snapshot archive pass failed')
# A successful process can have skipped every partition (for example a wrong
# ZooKeeper port). Verify the installed address/namespace, not only exit=0.
import runpy
archive = runpy.run_path('/usr/local/libexec/opentradingcore/archive-common-snapshots.py')
counts = {service: len(archive['ready_partitions'](p['zookeeper'], p['namespace'], service))
          for service in archive['SERVICES']}
if not all(counts.values()):
    raise SystemExit('Archive timer installed but original voter readiness is unavailable: ' + str(counts))
print(json.dumps({'timer': unit + '.timer', 'status': 'ACTIVE_INITIAL_PASS', 'ready_partitions': counts}))
'''


def host_prefix(system, context, endpoint, uid):
    if not endpoint.startswith('unix://') or not re.fullmatch(r'unix:///[A-Za-z0-9_./-]+', endpoint):
        raise ValueError('Snapshot archive requires a local Unix Docker endpoint')
    if system == 'Darwin':
        if context != 'colima' or not endpoint.endswith('/.colima/default/docker.sock'):
            raise ValueError('macOS snapshot archive currently requires the default Colima engine')
        return ['colima', 'ssh', '--', 'sudo', '-n'], 'unix:///var/run/docker.sock'
    if system != 'Linux':
        raise ValueError('Expected Linux or macOS with Colima')
    return ([] if uid == 0 else ['sudo', '-n']), endpoint


def payload(generation, address, mountpoint, endpoint):
    if not re.fullmatch(r'(?:mac|sim)-demo-\d{8}-\d{6}', generation):
        raise ValueError('Invalid simulation generation')
    match = re.fullmatch(r'127\.0\.0\.1:([0-9]{1,5})', address)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError('Expected the original local ZooKeeper client port')
    volume = generation + '-ready'
    suffix = '/volumes/' + volume + '/_data'
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+', mountpoint) or not mountpoint.endswith(suffix):
        raise ValueError('Unexpected local Common Docker volume path')
    docker_root = mountpoint[:-len(suffix)]
    service = (ROOT / 'config/systemd/opentradingcore-snapshot-archive@.service').read_text()
    service = service.replace('/var/lib/docker/volumes/%i/_data', docker_root + '/volumes/%i/_data')
    conf = (f'OTC_ARCHIVE_ZOOKEEPER={address}\nOTC_ARCHIVE_NAMESPACE=/otc/{generation}\n'
            f'DOCKER_HOST={endpoint}\nOTC_ARCHIVE_RETIRED_EPOCHS=true\n')
    return {'volume': volume, 'volumePath': mountpoint, 'zookeeper': address,
            'namespace': '/otc/' + generation, 'files': {
        '/usr/local/libexec/opentradingcore/archive-common-snapshots.py':
            (ROOT / 'scripts/archive-common-snapshots.py').read_text(),
        '/etc/systemd/system/opentradingcore-snapshot-archive@.service': service,
        '/etc/systemd/system/opentradingcore-snapshot-archive@.timer':
            (ROOT / 'config/systemd/opentradingcore-snapshot-archive@.timer').read_text(),
        f'/etc/opentradingcore/snapshot-archive/{volume}.conf': conf,
    }}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('generation')
    parser.add_argument('--zookeeper', required=True)
    parser.add_argument('--check', action='store_true', help='Verify the local host and original volume without writes')
    args = parser.parse_args()
    def read(*cmd):
        return subprocess.check_output(cmd, text=True, stderr=subprocess.PIPE, timeout=30).strip()
    context = read('docker', 'context', 'show')
    endpoint = read('docker', 'context', 'inspect', context, '-f', '{{.Endpoints.docker.Host}}')
    if os.environ.get('DOCKER_HOST') and not os.environ.get('DOCKER_CONTEXT'):
        endpoint = os.environ['DOCKER_HOST']
    prefix, host_endpoint = host_prefix(platform.system(), context, endpoint, os.getuid())
    rows = json.loads(read('docker', 'volume', 'inspect', args.generation + '-ready'))
    if len(rows) != 1 or rows[0]['Driver'] != 'local':
        raise ValueError('Snapshot archive requires the original local Common volume')
    request = payload(args.generation, args.zookeeper, rows[0]['Mountpoint'], host_endpoint)
    command = HOST_PREFLIGHT + "\nprint('Snapshot archive host preflight passed')\n" if args.check else HOST_INSTALL
    subprocess.run([*prefix, 'python3', '-c', command], input=json.dumps(request),
                   text=True, check=True, timeout=900)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit('Snapshot archive installation stopped: ' + str(error))

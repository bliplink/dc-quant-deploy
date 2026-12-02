#!/usr/bin/env python3
"""Observe Trade receipt-map occupancy without scanning, changing or evicting receipts."""
from datetime import datetime, timezone
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import tempfile


HERE = Path(__file__).resolve().parent
RUNTIME = runpy.run_path(str(HERE / 'verify-mac-demo-runtime.py'))
run, inspect, identity = (RUNTIME[key] for key in ('run', 'inspect', 'process_identity'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('generation', type=Path)
    args = parser.parse_args()
    root = args.generation.resolve(strict=True)
    if (root.parent != (Path.home() / '.opentradingcore').resolve()
            or not re.fullmatch(r'mac-demo-\d{8}-\d{6}', root.name)
            or run('uname', '-s').strip() != 'Darwin'
            or run('docker', 'context', 'show').strip() != 'colima'):
        parser.error('Expected the active local Mac Colima generation')
    gateway = inspect('dc-saas-gateway')
    if (not gateway['State']['Running']
            or gateway['Config']['Labels'].get('com.docker.compose.project') != root.name):
        raise RuntimeError('The selected generation is not active')
    os.umask(0o077)
    work = Path(tempfile.mkdtemp(prefix='trade-dedupe-capacity-', dir=root))
    fixtures = HERE.parent / 'tests/fixtures/async-rpo'
    template = 'T554TradeDedupeCapacityReadAgent'
    source = (fixtures / (template + '.java')).read_text()
    digest = hashlib.sha256(source.encode()).hexdigest()
    agent = template + '_' + digest[:24]
    generated = work / (agent + '.java')
    generated.write_text(source.replace('public final class ' + template + ' {',
                                        'public final class ' + agent + ' {', 1))
    java = Path(run('/usr/libexec/java_home', '-v', '1.8').strip())
    run(java / 'bin/javac', '-cp', java / 'lib/tools.jar', '-d', work,
        generated, fixtures / 'T554RpoAttach.java')
    manifest = work / 'MANIFEST.MF'
    manifest.write_text('Manifest-Version: 1.0\nAgent-Class: ' + agent + '\n\n')
    run(java / 'bin/jar', 'cfm', work / 'observer.jar', manifest, '-C', work, agent + '.class')
    result = dict(scope='Approximate live map occupancy; no retention or recovery authority',
                  at=datetime.now(timezone.utc).isoformat(), application_mutations=False,
                  observer_source_sha256=digest, participants=[])
    fields = {'at_millis', 'max_entries', 'applied', 'terminalOrders',
              'originalNewingFingerprints', 'keysByLocation', 'index_kind'}
    for slot in ('a', 'b'):
        name = root.name + '-trade-' + slot + '-hostready'
        before = inspect(name)
        if (not before['State']['Running']
                or before['Config']['Labels'].get('otc.mac.demo.generation') != root.name):
            raise RuntimeError('Original Trade voter is not running')
        node = before['Id']
        remote = '/tmp/' + work.name
        run('docker', 'cp', work, node + ':' + remote)
        run('docker', 'exec', node, 'java', '-cp', '/opt/java/openjdk/lib/tools.jar:' + remote,
            'T554RpoAttach', '1', remote + '/observer.jar', remote + '/occupancy.txt')
        raw = run('docker', 'exec', node, 'cat', remote + '/occupancy.txt')
        (work / (slot + '.txt')).write_text(raw)
        lines = raw.splitlines()
        if not lines or lines[0] != 'scope=APPROXIMATE_CAPACITY_NOT_RECOVERY_AUTHORITY':
            raise RuntimeError('Unexpected diagnostic scope')
        values = {}
        for line in lines[1:]:
            key, sep, value = line.partition('=')
            if not sep or key not in fields or key in values or not value.isdecimal():
                raise RuntimeError('Invalid scalar occupancy observation')
            values[key] = int(value)
        expected = fields - ({'originalNewingFingerprints'} if values.get('index_kind') == 1 else set())
        if values.keys() != expected or values['max_entries'] < 1 or values.get('index_kind') not in (0, 1):
            raise RuntimeError('Incomplete live occupancy observation')
        if identity(inspect(name)) != identity(before):
            raise RuntimeError('Trade process changed during observation')
        common = run('docker', 'exec', node, 'sha256sum',
                     '/srv/dc/dc/TradeSvr/lib/com.app.common-mac-demo.jar').split()[0]
        result['participants'].append(dict(container=name, container_id=node,
                                           common_sha256=common, **values))
    if identity(inspect('dc-saas-gateway')) != identity(gateway):
        raise RuntimeError('Active generation changed during observation')
    output = work / 'observation.json'
    output.write_text(json.dumps(result, indent=2) + '\n')
    print(output)
    for node in result['participants']:
        print(node['container'], 'applied=' + str(node['applied']),
              'terminal=' + str(node['terminalOrders']),
              ('legacy_eviction_limit=' if node['index_kind'] == 0 else 'legacy_residency_setting=')
              + str(node['max_entries']))


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Replace the two original read-only witnesses before a qualified Common voter rollout."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve().parent


def read(*command):
    return subprocess.check_output(list(map(str, command)), text=True, stderr=subprocess.PIPE, timeout=90).strip()


def execute(*command):
    subprocess.run(list(map(str, command)), check=True, stdout=subprocess.PIPE,
                   stderr=subprocess.PIPE, timeout=90)


def inspect(name):
    return json.loads(read('docker', 'inspect', name))[0]


def launch_flags(old, name):
    config, host = old['Config'], old['HostConfig']
    if (config['Entrypoint'] != ['java'] or host['NetworkMode'] != 'host'
            or host['RestartPolicy'] != {'Name': 'unless-stopped', 'MaximumRetryCount': 0}
            or host['Memory'] != 512 * 1024 ** 2 or host.get('Tmpfs') or host.get('VolumesFrom')
            or config.get('User') or host.get('Privileged') or host.get('Devices')
            or len(config['Cmd'] or []) < 2 or config['Cmd'][-2] !=
            'com.app.common.replication.CommonCertifiedFirstReadyE2WitnessProcess'):
        raise ValueError('Unexpected original witness process contract')
    flags = ['--name', name, '--network', 'host', '--restart', 'unless-stopped',
             '--memory', str(host['Memory']), '--entrypoint', 'java', '-w', config['WorkingDir'],
             '--log-driver', host['LogConfig']['Type']]
    for key, value in sorted(host['LogConfig']['Config'].items()):
        flags += ['--log-opt', key + '=' + value]
    for key, value in sorted(config['Labels'].items()):
        if key not in ('dc.common.jar.sha256', 'dc.common.revision', 'dc.common.qualification.sha256',
                       'dc.demo.common.upgrade.base'):
            flags += ['--label', key + '=' + value]
    for value in config['Env']:
        flags += ['-e', value]
    for bind in host.get('Binds') or []:
        flags += ['-v', bind]
    for mount in host.get('Mounts') or []:
        if (mount['Type'] != 'volume' or mount.get('ReadOnly') is not True
                or set(mount) - {'Type', 'Source', 'Target', 'ReadOnly', 'VolumeOptions'}
                or set(mount.get('VolumeOptions') or {}) != {'Subpath'}):
            raise ValueError('Unexpected witness volume mount')
        values = [mount['Source'], mount['Target'], mount['VolumeOptions']['Subpath']]
        if any(',' in value for value in values):
            raise ValueError('Unsafe witness volume option')
        flags += ['--mount', 'type=volume,source=' + values[0] + ',target=' + values[1]
                  + ',volume-subpath=' + values[2] + ',readonly']
    return flags


def require_same_storage_and_process(old, new, path, digest):
    # Docker may reorder these lists while merging image and run config.
    # Compare complete values, preserving duplicates, rather than weakening
    # the check to environment key names or mount destinations.
    if (sorted(new['HostConfig']['Binds'] or []) != sorted(old['HostConfig']['Binds'] or [])
            or new['HostConfig']['Mounts'] != old['HostConfig']['Mounts']
            or new['Config']['Cmd'] != old['Config']['Cmd']
            or sorted(new['Config']['Env']) != sorted(old['Config']['Env'])
            or read('docker', 'exec', new['Id'], 'sha256sum', path).split()[0] != digest):
        raise RuntimeError('Qualified witness changed original storage, invocation or bytes')


def verify_application_base(root, kind, original, signer, overlay, qualified, state):
    """A prior witness was built on the then-current voter application.
    Bind both immutable images to the original build and predecessor Common."""
    prior = original['Config']['Labels']['dc.common.jar.sha256']
    pair = overlay['images'][kind]
    base = pair['base']
    if (overlay['generation'] != root.name
            or overlay['status'] != 'BUILT_COMMON_ONLY_NOT_DEPLOYED_BUSINESS_ACCEPTANCE_REQUIRED'
            or set(overlay['images']) != {'order', 'trade'}
            or overlay['common_sha256'] != qualified['common_sha256']
            or overlay['common_revision'] != qualified['common_revision']
            or overlay['qualification_sha256'] != hashlib.sha256(state.read_bytes()).hexdigest()
            or Path(overlay['candidate']).resolve() != state.parent.parent
            or not re.fullmatch(r'[a-f0-9]{64}', prior) or prior != overlay['previous_common_sha256']
            or not re.fullmatch(r'sha256:[a-f0-9]{64}', base)
            or not re.fullmatch(r'sha256:[a-f0-9]{64}', pair['image'])
            or signer['Image'] != pair['image']
            or signer['Config']['Labels']['dc.demo.common.upgrade.base'] != base):
        raise ValueError('Prior witness differs from the voter overlay inventory')
    path = '/srv/dc/dc/' + kind.title() + 'Svr/lib/com.app.common-mac-demo.jar'
    for image, expected in ((original['Image'], prior), (base, prior), (pair['image'], qualified['common_sha256'])):
        if (not re.fullmatch(r'sha256:[a-f0-9]{64}', image)
                or read('docker', 'image', 'inspect', '-f', '{{.Id}}', image) != image
                or read('docker', 'run', '--rm', '--network', 'none', '--entrypoint',
                        'sha256sum', image, path).split()[0] != expected):
            raise ValueError('Prior witness or voter Common bytes changed')


def installed_witness_images(root, release, evidence, overlay_file=None):
    """A reviewed application overlay may have changed the voters after the
    last Common rollout. Bind the running signers to that exact rollout."""
    path = evidence.resolve(strict=True)
    if (path.name != 'evidence.json' or path.parent.parent != root
            or not path.parent.name.startswith('qualified-common-witnesses-')):
        raise ValueError('Expected original witness evidence for this generation')
    record = json.loads(path.read_text())
    candidate = Path(release['common_qualification_candidate']).resolve(strict=True)
    state = candidate / 'qualification/state.json'
    qualified = runpy.run_path(str(HERE / 'qualify-mac-common-candidate.py'))[
        'require_complete_qualification'](candidate, Path(release['common_fault_result']))
    rows = record['participants']
    if (record['status'] != 'WITNESSES_UPDATED_VOTERS_NOT_UPDATED_BUSINESS_ACCEPTANCE_REQUIRED'
            or record['qualification'] != str(state)
            or record['common_sha256'] != release['common_sha256']
            or qualified['common_sha256'] != release['common_sha256']
            or qualified['common_revision'] != release['common_revision']
            or len(rows) != 2 or {r['service'] for r in rows} != {'order', 'trade'}):
        raise ValueError('Previous witnesses differ from the active qualified release')
    if not overlay_file and record.get('overlay_file'):
        overlay_file = Path(record['overlay_file'])
    overlay = None
    if overlay_file:
        raw = overlay_file.resolve(strict=True).read_bytes()
        if record.get('overlay_sha256') and record['overlay_sha256'] != hashlib.sha256(raw).hexdigest():
            raise ValueError('Previous build inventory changed')
        overlay = json.loads(raw)
    result = {}
    for row in rows:
        kind = row['service']
        if (row['stage'] != 'same-storage-qualified-witness-started'
                or not re.fullmatch(r'[0-9a-f]{64}', row['replacement_id'])):
            raise ValueError('Previous witness replacement was not verified')
        signer = inspect(row['replacement_id'])
        labels = signer['Config']['Labels']
        original = json.loads((path.parent / (kind + '-original-private.json')).read_text())
        if (signer['Id'] != row['replacement_id'] or original['Id'] != row['original_id']
                or original['Name'] != '/' + root.name + '-' + kind + '-witness'
                or labels['dc.common.jar.sha256'] != qualified['common_sha256']
                or labels['dc.common.revision'] != qualified['common_revision']
                or labels['dc.common.qualification.sha256'] != hashlib.sha256(state.read_bytes()).hexdigest()):
            raise ValueError('Installed signer differs from its original rollout evidence')
        if labels['dc.demo.common.upgrade.base'] != original['Image']:
            if overlay is None:
                raise ValueError('Prior voter build inventory required for a different witness base')
            verify_application_base(root, kind, original, signer, overlay, qualified, state)
        result[kind] = (signer['Id'], signer['Image'])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('generation', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('images', type=Path)
    prior_source = parser.add_mutually_exclusive_group()
    prior_source.add_argument('--installed-witnesses', type=Path,
                              help='Completed witness rollout for the active release before voter application overlays')
    prior_source.add_argument('--previous-images', type=Path,
                        help='Fully qualified Common-only overlay inventory currently in use')
    parser.add_argument('--installed-overlay', type=Path,
                        help='Original Common image inventory for witnesses built on a different voter base')
    parser.add_argument('--resume', type=Path,
                        help='Observe an existing replacement and continue the untouched witness')
    args = parser.parse_args()
    candidate = args.candidate.resolve(strict=True)
    state_file = candidate / 'qualification/state.json'
    state = json.loads(state_file.read_text())
    qualification = runpy.run_path(str(HERE / 'qualify-mac-common-candidate.py'))[
        'require_complete_qualification'](candidate, Path(state['physical_result']))
    # Qualification is required before Docker access, including read-only preflight.
    root = args.generation.resolve(strict=True)
    if (root.parent != (Path.home() / '.opentradingcore').resolve()
            or not re.fullmatch(r'mac-demo-\d{8}-\d{6}', root.name)
            or read('uname', '-s') != 'Darwin' or read('docker', 'context', 'show') != 'colima'):
        raise ValueError('Expected the original active Mac Colima generation')
    lease = (root.parent / '.mac-demo-fresh.lock').open('a')
    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fresh = runpy.run_path(str(HERE / 'mac-demo-fresh.py'))
    release = fresh['env_pairs'](root / 'common-release.env')
    images = json.loads(args.images.read_text())
    previous = None
    if args.previous_images:
        previous, _ = runpy.run_path(str(HERE / 'qualify-mac-common-candidate.py'))[
            'require_previous_common_images'](root, args.previous_images, release['common_sha256'])
    previous_sha = previous['common_sha256'] if previous else release['common_sha256']
    digest = qualification['common_sha256']
    if (not fresh['verified_common_release'](release) or digest == release['common_sha256']
            or images['status'] != 'BUILT_COMMON_ONLY_NOT_DEPLOYED_BUSINESS_ACCEPTANCE_REQUIRED'
            or images['generation'] != root.name or images['common_sha256'] != digest
            or images['common_revision'] != qualification['common_revision']
            or images['previous_common_sha256'] != release['common_sha256']
            or images['qualification_sha256'] != hashlib.sha256(state_file.read_bytes()).hexdigest()):
        raise ValueError('Common images differ from the complete original qualification')
    record = None
    if args.resume:
        evidence = args.resume.resolve(strict=True)
        if (evidence.name != 'evidence.json' or evidence.parent.parent != root
                or not evidence.parent.name.startswith('qualified-common-witnesses-')):
            raise ValueError('Resume requires original local witness maintenance evidence')
        record = json.loads(evidence.read_text())
        if (record.get('status') != 'NO_GO' or record.get('common_sha256') != digest
                or record.get('qualification') != str(state_file)
                or not record.get('participants')
                or len(record['participants']) > 2
                or len({row['service'] for row in record['participants']}) != len(record['participants'])
                or any(row['service'] not in fresh['SERVICES'] for row in record['participants'])):
            raise ValueError('Resume evidence differs from the qualified witness maintenance')
        output = evidence.parent
        backup = output / ('before-resume-' + datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S') + '.json')
        with backup.open('x') as file:
            json.dump(record, file, indent=2)
    else:
        fresh['require_witness_runtime_storage'](root, previous_sha)
    if args.installed_overlay and not args.installed_witnesses:
        raise ValueError('Installed witness evidence is required with a prior overlay')
    installed = installed_witness_images(root, release, args.installed_witnesses,
                                         args.installed_overlay) if args.installed_witnesses else {}
    expected_witnesses = {kind: digest if record and any(
        row['service'] == kind and row.get('replacement_id') for row in record['participants'])
        else previous_sha for kind in fresh['SERVICES']}
    # Both identities are anchored in the complete qualification and original
    # maintenance evidence above. Keep every existing strict/ACK/storage check.
    runpy.run_path(str(HERE / 'verify-mac-demo-robot-capacity.py'))['require_strict_demo'](
        root, witness_common_sha256=expected_witnesses,
        approved_common_shas={release['common_sha256'], previous_sha})
    plans = []
    for kind, service in fresh['SERVICES'].items():
        name = root.name + '-' + kind + '-witness'
        old = inspect(name)
        prior = next((row for row in record['participants'] if row['service'] == kind), None) if record else None
        if prior:
            if (not prior.get('replacement_id') or old['Id'] != prior['replacement_id']
                    or not old['State']['Running'] or old['RestartCount']):
                raise ValueError('Existing replacement is uncertain; preserve both signers without restarting')
            original = json.loads((output / (kind + '-original-private.json')).read_text())
            retained = inspect(prior['retained_name'])
            if (retained['Id'] != prior['original_id'] or retained['Id'] != original['Id']
                    or retained['State']['Running'] or retained['HostConfig']['RestartPolicy']['Name'] != 'no'):
                raise ValueError('Original witness must remain stopped and retained')
            launch_flags(old, name)
            old = original
        image = images['images'][kind]['image']
        base = images['images'][kind]['base']
        expected_old = previous['images'][kind]['image'] if previous else base
        if installed:
            expected_id, expected_old = installed[kind]
            if old['Id'] != expected_id:
                raise ValueError('Running witness differs from the completed replacement')
        if not re.fullmatch(r'sha256:[a-f0-9]{64}', image) or old['Image'] != expected_old:
            raise ValueError('Witness image no longer matches the original service base')
        new_image = json.loads(read('docker', 'image', 'inspect', image))[0]
        labels = new_image['Config']['Labels']
        if (labels.get('dc.common.jar.sha256') != digest
                or labels.get('dc.common.revision') != qualification['common_revision']
                or labels.get('dc.demo.common.upgrade.base') != base):
            raise ValueError('Target witness image is not the qualified Common overlay')
        path = '/srv/dc/dc/' + service + '/lib/com.app.common-mac-demo.jar'
        if read('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'sha256sum', image, path).split()[0] != digest:
            raise ValueError('Target witness has different Common bytes')
        for slot in ('a', 'b'):
            voter = root.name + '-' + kind + '-' + slot + '-hostready'
            if read('docker', 'exec', voter, 'sha256sum', path).split()[0] not in {release['common_sha256'], previous_sha}:
                raise ValueError('Upgrade witnesses before replacing any original voter')
        if prior:
            current = inspect(prior['replacement_id'])
            if current['Image'] != image:
                raise ValueError('Existing witness has a different qualified image')
            require_same_storage_and_process(old, current, path, digest)
        plans.append((kind, name, old, image, path, launch_flags(old, name), prior))
    os.umask(0o077)
    if record is None:
        output = Path(tempfile.mkdtemp(prefix='qualified-common-witnesses-', dir=root))
        record = dict(status='NO_GO', common_sha256=digest, qualification=str(state_file), participants=[],
                      overlay_file=str(args.images.resolve(strict=True)),
                      overlay_sha256=hashlib.sha256(args.images.read_bytes()).hexdigest())

    def save():
        temporary = output / 'evidence.pending'
        temporary.write_text(json.dumps(record, indent=2) + '\n')
        temporary.replace(output / 'evidence.json')

    save()
    for kind, name, old, image, path, flags, prior in plans:
        if prior:
            # Observation only. Do not stop, rename or launch either signer.
            prior['stage'] = 'same-storage-qualified-witness-started'
            save()
            continue
        retained = name + '-retained-' + datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
        (output / (kind + '-original-private.json')).write_text(json.dumps(old, indent=2) + '\n')
        entry = dict(service=kind, original_id=old['Id'], retained_name=retained, stage='before-stop')
        record['participants'].append(entry)
        save()
        execute('docker', 'stop', '--time', '15', old['Id'])
        execute('docker', 'update', '--restart', 'no', old['Id'])
        execute('docker', 'rename', old['Id'], retained)
        entry['stage'] = 'original-retained'
        save()
        try:
            identifier = read('docker', 'run', '-d', *flags, image, *old['Config']['Cmd'])
            entry.update(replacement_id=identifier, stage='replacement-started')
            save()
            deadline = time.monotonic() + 120
            marker = 'COMMON_FIRST_READY_E2_WITNESS_STARTED'
            while time.monotonic() < deadline:
                new = inspect(identifier)
                if not new['State']['Running'] or new['RestartCount']:
                    raise RuntimeError('Qualified witness exited or restarted before acceptance')
                logs = subprocess.run(['docker', 'logs', identifier], text=True, capture_output=True, timeout=15)
                if marker in logs.stdout + logs.stderr:
                    break
                time.sleep(1)
            else:
                raise RuntimeError('Qualified witness did not enter its existing Common entrypoint')
            new = inspect(identifier)
            require_same_storage_and_process(old, new, path, digest)
            entry['stage'] = 'same-storage-qualified-witness-started'
            save()
        except Exception:
            entry['stage'] = 'failed-original-retained'
            save()
            # Preserve both processes and logs for review; never start a second
            # signer automatically when replacement identity is uncertain.
            raise
    fresh['require_witness_runtime_storage'](root, digest)
    record['status'] = 'WITNESSES_UPDATED_VOTERS_NOT_UPDATED_BUSINESS_ACCEPTANCE_REQUIRED'
    save()
    print(output / 'evidence.json')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit('Common witness maintenance stopped: ' +
                 (str(error) if not isinstance(error, subprocess.SubprocessError)
                  else 'Docker operation failed; original processes and private evidence retained'))

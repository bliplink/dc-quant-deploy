#!/usr/bin/env python3
"""Build a qualified Common-only replacement, retaining the running business bytes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys


HERE = Path(__file__).resolve().parent


def read(*command):
    return subprocess.check_output(list(map(str, command)), text=True, stderr=subprocess.PIPE, timeout=90).strip()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def local_base(base, kind):
    # BuildKit parses FROM sha256:<id> as docker.io/library/sha256:<tag>.
    # Give the existing immutable image a private local name and verify its
    # resolution before using it. This changes no running container.
    if kind not in ('order', 'trade') or not re.fullmatch(r'sha256:[a-f0-9]{64}', base):
        raise ValueError('Expected an immutable local service base')
    name = 'local/otc-qualified-common-base-' + kind + ':' + base.split(':')[1]
    subprocess.run(['docker', 'image', 'tag', base, name], check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if read('docker', 'image', 'inspect', '-f', '{{.Id}}', name) != base:
        raise ValueError('Local base tag does not resolve to the original immutable image')
    return name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('generation', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--previous-images', type=Path,
                        help='Original fully qualified Common-only overlay inventory already in use')
    args = parser.parse_args()
    candidate = args.candidate.resolve(strict=True)
    state_file = candidate / 'qualification/state.json'
    state = json.loads(state_file.read_text())
    qualification = runpy.run_path(str(HERE / 'qualify-mac-common-candidate.py'))[
        'require_complete_qualification'](candidate, Path(state['physical_result']))
    qualification_sha = sha(state_file)
    # No Docker command or output creation precedes exact-JAR qualification.
    root = args.generation.resolve(strict=True)
    output = args.output.absolute()
    if (root.parent != (Path.home() / '.opentradingcore').resolve()
            or not re.fullmatch(r'mac-demo-\d{8}-\d{6}', root.name)
            or not args.output.is_absolute() or output.exists()
            or read('uname', '-s') != 'Darwin' or read('docker', 'context', 'show') != 'colima'):
        raise ValueError('Expected the active Mac generation and a new absolute artifact directory')
    fresh = runpy.run_path(str(HERE / 'mac-demo-fresh.py'))
    release = fresh['env_pairs'](root / 'common-release.env')
    if not fresh['verified_common_release'](release):
        raise ValueError('The running generation has no verified original Common release')
    previous = None
    if args.previous_images:
        previous, _ = runpy.run_path(str(HERE / 'qualify-mac-common-candidate.py'))[
            'require_previous_common_images'](root, args.previous_images, release['common_sha256'])
    digest = qualification['common_sha256']
    if digest == release['common_sha256']:
        raise ValueError('Common is unchanged; retain the existing images')
    os.umask(0o077)
    output.mkdir()
    shutil.copyfile(candidate / 'common-tested-class-bytes.jar', output / 'common.jar')
    if sha(output / 'common.jar') != digest:
        raise ValueError('Frozen Common bytes changed before the image build')
    result = dict(status='NO_GO_NOT_DEPLOYED', generation=root.name,
                  previous_common_sha256=release['common_sha256'], common_sha256=digest,
                  common_revision=qualification['common_revision'], candidate=str(candidate),
                  qualification_sha256=qualification_sha, images={})

    def save():
        pending = output / 'images.pending'
        pending.write_text(json.dumps(result, indent=2) + '\n')
        pending.replace(output / 'images.json')

    save()
    for kind, service in [('order', 'OrderSvr'), ('trade', 'TradeSvr')]:
        plan = json.loads((root / f'common/config-hostready/{kind}/A/voter-launch.json').read_text())
        base = plan['image']
        if not re.fullmatch(r'sha256:[a-f0-9]{64}', base):
            raise ValueError('Expected the original immutable service image')
        for slot in ('a', 'b'):
            live = json.loads(read('docker', 'inspect', f'{root.name}-{kind}-{slot}-hostready'))[0]
            accepted = {base} | ({previous['images'][kind]['image']} if previous else set())
            if (not live['State']['Running'] or live['Image'] not in accepted
                    or live['Config']['Labels'].get('otc.mac.demo.generation') != root.name):
                raise ValueError('Running business images differ; review application overlays before a Common replacement')
            expected_common = release['common_sha256'] if live['Image'] == base else previous['common_sha256']
            live_common = read('docker', 'exec', live['Id'], 'sha256sum',
                              f'/srv/dc/dc/{service}/lib/com.app.common-mac-demo.jar').split()[0]
            if live_common != expected_common:
                raise ValueError('Running previous overlay differs from its qualified Common bytes')
        path = f'/srv/dc/dc/{service}/lib/com.app.common-mac-demo.jar'
        libraries = read('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'sh', base,
                         '-c', 'find "$1/lib" -maxdepth 1 -name "com.app.common*.jar" -print',
                         '--', f'/srv/dc/dc/{service}').splitlines()
        if libraries != [path]:
            raise ValueError('Common class loading is ambiguous in the original service image')
        original = read('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'sha256sum', base, path)
        if original.split()[0] != release['common_sha256']:
            raise ValueError('Original service image no longer matches the recorded Common release')
        shared = read('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'sha256sum', base,
                      f'/srv/dc/dc/{service}/lib/com.app.dc-mac-demo.jar')
        if shared.split()[0] != release['shared_sha256']:
            raise ValueError('Original service image changed the recorded shared library')
        context = output / kind
        context.mkdir()
        shutil.copyfile(output / 'common.jar', context / 'common.jar')
        base_name = local_base(base, kind)
        (context / 'Dockerfile').write_text(
            f'FROM {base_name}\nCOPY common.jar {path}\n'
            f'LABEL dc.demo.common.upgrade.base={base} dc.common.jar.sha256={digest} '
            f'dc.common.revision={qualification["common_revision"]} '
            f'dc.common.qualification.sha256={qualification_sha}\n')
        image = f'local/otc-qualified-common-{kind}:{digest[:16]}'
        with (output / f'{kind}-image.log').open('x') as log:
            subprocess.run(['docker', 'build', '--network', 'none', '-t', image, str(context)],
                           stdout=log, stderr=subprocess.STDOUT, check=True, timeout=300)
        if read('docker', 'image', 'inspect', '-f', '{{.Id}}', base_name) != base:
            raise ValueError('Local base changed while building the qualified overlay')
        identifier = read('docker', 'image', 'inspect', '-f', '{{.Id}}', image)
        if read('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'sha256sum', identifier, path).split()[0] != digest:
            raise ValueError('Built image differs from the qualified Common JAR')
        result['images'][kind] = dict(base=base, image=identifier, tag=image)
        save()
    if sha(state_file) != qualification_sha:
        raise ValueError('Qualification changed while building the images')
    result['status'] = 'BUILT_COMMON_ONLY_NOT_DEPLOYED_BUSINESS_ACCEPTANCE_REQUIRED'
    save()
    print(output / 'images.json')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit('Common overlay build stopped: ' + (str(error) if not isinstance(error, subprocess.SubprocessError)
                                                  else 'Docker operation failed; inspect private build logs'))

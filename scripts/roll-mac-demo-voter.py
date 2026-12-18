#!/usr/bin/env python3
"""Replace one voter in the active, verified Mac Demo; Common does all handoffs."""
import argparse
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import zlib


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tests"))
from t457_readonly_common_ha_preflight import common_sha, manifest_generation, parse_manifest  # noqa: E402

FRESH = runpy.run_path(str(HERE / "mac-demo-fresh.py"))
ROBOT_TRAFFIC = runpy.run_path(str(HERE / "mac-demo-robot-traffic.py"))
read, run = FRESH["read"], FRESH["run"]


def require_reviewed_class_overlay(path, service, original_image, common):
    """Deployment inventory only; never grants a role or relaxes Common proof."""
    value = json.loads(path.read_text())
    if (set(value) != {"schema", "service", "base_image", "image", "common_sha256",
                       "source_revision", "classes"}
            or value["schema"] != 1 or value["service"] != service
            or value["base_image"] != original_image or value["common_sha256"] != common
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", value["image"])
            or not re.fullmatch(r"[a-f0-9]{40}", value["source_revision"])
            or not isinstance(value["classes"], dict) or not 1 <= len(value["classes"]) <= 32):
        raise RuntimeError("Class overlay does not identify the exact service, base and qualified Common")
    for name, hashes in value["classes"].items():
        if (not re.fullmatch(r"classes/com/app/dc/[A-Za-z0-9_$/]+\.class", name)
                or set(hashes) != {"before", "after"}
                or any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in hashes.values())
                or hashes["before"] == hashes["after"]):
            raise RuntimeError("Class overlay must list only exact changed business class files")
    return value


def require_exact_class_changes(before, after, classes):
    def inventory(lines):
        result = {}
        for line in lines:
            match = re.fullmatch(r"([a-f0-9]{64})  ([^\r\n]+)", line)
            if not match or match[2] in result:
                raise RuntimeError("Ambiguous application image file inventory")
            result[match[2]] = match[1]
        return result
    old, new = inventory(before), inventory(after)
    if old.keys() != new.keys():
        raise RuntimeError("Class overlay added or removed application or dependency files")
    changed = {name for name in old if old[name] != new[name]}
    if changed != classes.keys() or any(old[name] != row["before"] or new[name] != row["after"]
                                          for name, row in classes.items()):
        raise RuntimeError("Class overlay differs from the exact reviewed business class changes")


def witness_wal_budget(path):
    # This is a generated Java properties file, not a shell env file: env_pairs
    # deliberately excludes dotted property names such as wal.maxBytes.
    rows = [line.strip() for line in path.read_text().splitlines()
            if re.match(r'^\s*wal\.maxBytes(?:\s|[=:]|$)', line)]
    if len(rows) != 1 or not re.fullmatch(r'wal\.maxBytes\s*[=:]\s*[1-9][0-9]*', rows[0]):
        raise RuntimeError('Expected one explicit generated witness WAL byte budget')
    value = int(re.split(r'[=:]', rows[0], maxsplit=1)[1].strip())
    if value >= 2 ** 63:
        raise RuntimeError('Witness WAL byte budget exceeds the existing Java runtime bound')
    return value


def with_wal_rotation(flags, rotation_bytes, qualified, peer_common, recovery_budget):
    """Configure the existing Common property only after peer compatibility."""
    result = list(flags)
    if rotation_bytes is None:
        return result
    if (not qualified or isinstance(rotation_bytes, bool) or not isinstance(rotation_bytes, int)
            or rotation_bytes != 0 and not 64 * 1024 ** 2 <= rotation_bytes <= 1024 ** 3
            or not 0 <= rotation_bytes < recovery_budget):
        raise RuntimeError("WAL rotation requires a qualified Common and a bounded recovery budget")
    if rotation_bytes and qualified.get("automatic_wal_rotation_and_raw_reclaim") is not True:
        raise RuntimeError("Common automatic WAL rotation and reclaim have no exact physical proof")
    if rotation_bytes and peer_common != qualified["common_sha256"]:
        raise RuntimeError("Upgrade the physical peer before enabling Common WAL rotation")
    key = "JAVA_TOOL_OPTIONS="
    matches = []
    for i in range(0, len(result), 2):
        if result[i] == "-e":
            if result[i + 1].startswith(key):
                matches.append(i + 1)
            elif "-Dcommon.strict.wal.rotationBytes" in result[i + 1]:
                raise RuntimeError("Conflicting Common rotation environment")
    if len(matches) != 1:
        raise RuntimeError("Expected one recorded JAVA_TOOL_OPTIONS environment")
    index = matches[0]
    options = shlex.split(result[index][len(key):])
    prefix = "-Dcommon.strict.wal.rotationBytes="
    if sum(value.startswith(prefix) for value in options) > 1:
        raise RuntimeError("Ambiguous Common WAL rotation property")
    options = [value for value in options if not value.startswith(prefix)]
    options.append(prefix + str(rotation_bytes))
    result[index] = key + shlex.join(options)
    return result


class BoundedFaultLog:
    """Private diagnostic head only. Never grants roles, ACK or recovery."""
    LIMIT = 64 * 1024 * 1024

    def __init__(self, directory, label, container):
        if not re.fullmatch(r'[a-f0-9]{64}', container) or not re.fullmatch(r'[a-z-]+', label):
            raise ValueError('Fault diagnostics require an exact container ID and fixed label')
        self.path = directory / ('diagnostic-' + label + '-first.log')
        since = (datetime.now() - timedelta(seconds=5)).astimezone().isoformat()
        self.row = {'scope': 'BOUNDED_READ_ONLY_DIAGNOSTIC_NOT_ACCEPTANCE', 'container_id': container,
                    'file': self.path.name, 'since': since, 'limit_bytes': self.LIMIT,
                    'bytes': 0, 'limit_reached': False}
        self.sink = self.path.open('xb')
        try:
            self.process = subprocess.Popen(['docker', 'logs', '--timestamps', '--follow', '--since',
                since, container], stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT)
        except BaseException:
            self.sink.close()
            raise
        self.thread = threading.Thread(target=self._copy, daemon=True)
        self.thread.start()

    def _copy(self):
        try:
            with self.sink:
                while self.row['bytes'] < self.LIMIT:
                    chunk = self.process.stdout.read(min(65536, self.LIMIT - self.row['bytes']))
                    if not chunk:
                        return
                    self.sink.write(chunk)
                    self.row['bytes'] += len(chunk)
                self.row['limit_reached'] = True
                self.process.terminate()  # Only our read-only Docker log client.
        except (OSError, ValueError) as error:
            self.row['capture_error'] = type(error).__name__
        finally:
            self.process.stdout.close()

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self.thread.join(timeout=5)
        self.row['client_exit_code'] = self.process.returncode
        self.row['capture_finished'] = not self.thread.is_alive()
        if self.row['capture_finished']:
            digest = hashlib.sha256()
            with self.path.open('rb') as saved:
                for chunk in iter(lambda: saved.read(65536), b''):
                    digest.update(chunk)
            self.row['sha256'] = digest.hexdigest()
        return dict(self.row)


def inspect(name):
    result = subprocess.run(["docker", "inspect", name], capture_output=True, text=True, timeout=15)
    return json.loads(result.stdout)[0] if result.returncode == 0 else None


def physical_hashes(container, service, physical, survivor, local_rows, strict_rows):
    node = service + physical
    root = f"{FRESH['VOLUMES']['ready']}/{service}/{node}"
    files = {}
    for partition, local in sorted(local_rows.items()):
        local_epoch = local["epoch"]
        strict_epoch = strict_rows[partition]["epoch"]
        wal = "local-async-business.wal" if physical == survivor else "local-async-replica.wal"
        files[f"{partition}/wal"] = f"{root}/{service}/{node}/{partition}/epoch-{local_epoch}/{wal}"
        files[f"{partition}/snapshot"] = (f"{root}/recovery-exchange/{service}/{partition}/epoch-{strict_epoch - 1}"
                                          f"/target/original-e{strict_epoch}-{node}.genesis")
    commands = ["set -eu"]
    for label, path in files.items():
        quoted = shlex.quote(path)
        size_test = "-s" if label.endswith("/snapshot") else "-f"
        commands.append(f"test {size_test} {quoted}; test ! -L {quoted}; printf '%s ' {label}; sha256sum {quoted}")
    result = run("docker", "exec", "-i", container, "sh", "-s", input="\n".join(commands) + "\n",
                 capture=True, timeout=180).stdout
    hashes = {}
    for line in result.splitlines():
        label, digest, file = line.split(maxsplit=2)
        if label not in files or label in hashes or files[label] != file or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise RuntimeError("Unexpected physical Common hash response")
        hashes[label] = digest
    if hashes.keys() != files.keys():
        raise RuntimeError("Missing real physical Common WAL or snapshot")
    return hashes


def require_repairable_strict_return(failed, current, generation, service, slot, fault,
                                   old, survivor, original_lease, survivor_lease, previous_common):
    """Resume a deployment only; Common still owns every role transition.
    A non-Home placement is eligible only at the exact strict intermediate
    epoch of this failed return, with both original processes still alive."""
    initial, local = failed.get('initial', {}), failed.get('survivor_local', {})
    if (failed.get('stage') != 'failed' or not failed.get('failure')
            or failed.get('generation') != generation or failed.get('service') != service
            or failed.get('slot') != slot or failed.get('fault') != fault
            or failed.get('common_sha256') != previous_common
            or failed.get('replacement_id') != old['Id'] or failed.get('survivor_id') != survivor['Id']
            or failed.get('survivor_lease') != survivor_lease
            or not original_lease or not survivor_lease or original_lease == survivor_lease
            or any(not row['State']['Running'] or row.get('RestartCount') for row in (old, survivor))
            or set(current) != {f'P{i:03d}' for i in range(256)}
            or initial.keys() != current.keys() or local.keys() != current.keys()):
        raise RuntimeError('Failed return no longer identifies the same live strict physical pair')
    peer = 'B' if slot == 'A' else 'A'
    for partition, row in current.items():
        home = 'A' if int(partition[1:]) < 128 else 'B'
        before, degraded = initial[partition], local[partition]
        expected_home_epoch = before['epoch'] + 2 + (home == slot)
        home_position = row['primary'] == service + home and row['epoch'] == expected_home_epoch
        intermediate = (home == slot and row['primary'] == service + peer
                        and row['epoch'] == before['epoch'] + 2)
        if (before['state'] != 'READY' or before['policy'] != 'STRICT_QUORUM'
                or before['primary'] != service + home or before['replica'] != service + ('B' if home == 'A' else 'A')
                or degraded != dict(state='READY', policy='LOCAL_DURABLE_ASYNC', primary=service + peer,
                                    replica=service + slot, epoch=before['epoch'] + 1)
                or row['state'] != 'READY' or row['policy'] != 'STRICT_QUORUM'
                or not (home_position or intermediate)
                or {row['primary'], row['replica']} != {service + 'A', service + 'B'}):
            raise RuntimeError('Repair cannot accept an unready, unrelated or unreplicated partition')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("generation", type=Path)
    parser.add_argument("service", choices=("order", "trade"))
    parser.add_argument("slot", choices=("A", "B"))
    parser.add_argument("--fault", choices=("term", "kill"), default="term")
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--hold-local", type=int, default=0, help="Seconds to allow a business probe before return")
    business = parser.add_mutually_exclusive_group()
    business.add_argument("--signed-business", dest="business_mode", action="store_const", const="funded",
                          help="Place one authenticated funded match across the real failover")
    business.add_argument("--order-only-business", dest="business_mode", action="store_const", const="order-only",
                          help="Verify unfunded matching while the Order cluster has one voter")
    parser.add_argument("--robot-traffic", action="store_true", help="Require continuous Robot and Tape evidence across the fault")
    parser.add_argument("--robot-location", help="Track this existing Robot tenant across the fault")
    parser.add_argument("--resume", type=Path, help="Continue a failed exercise from its witnessed LOCAL or already-started return")
    parser.add_argument("--replacement-image", help="Use a reviewed application overlay with the exact original Common and shared JARs")
    parser.add_argument("--qualified-common", type=Path,
                        help="Allow only this fully qualified Common candidate in a Common-only image replacement")
    parser.add_argument("--previous-images", type=Path,
                        help="Fully qualified Common-only overlays currently running")
    parser.add_argument("--reviewed-class-overlay", type=Path,
                        help="Exact reviewed business class changes over the same qualified Common")
    parser.add_argument("--repair-return", type=Path,
                        help="Replace a known failed return after all partitions regained real strict replication")
    parser.add_argument("--common-wal-rotation-bytes", type=int,
                        help="Configure qualified Common rotation; nonzero requires an upgraded physical peer")
    args = parser.parse_args()
    root = args.generation.resolve(strict=True)
    generation, kind, slot = root.name, args.service, args.slot
    if (root.parent != FRESH["LOCAL"].resolve() or not re.fullmatch(r"mac-demo-\d{8}-\d{6}", generation)
            or read("uname", "-s") != "Darwin" or read("docker", "context", "show") != "colima"
            or not 60 <= args.timeout <= 3600 or not 0 <= args.hold_local <= 600):
        raise RuntimeError("Expected the exact active Mac generation and bounded recovery waits")
    if args.business_mode == "order-only" and kind != "order":
        raise RuntimeError("Order-only matching exercises the Order cluster")
    if args.robot_location and (not args.robot_traffic or not ROBOT_TRAFFIC["SAFE"].fullmatch(args.robot_location)):
        raise RuntimeError("Robot location requires an exact tenant identifier and --robot-traffic")
    if args.resume and (args.business_mode or args.robot_traffic):
        raise RuntimeError("A fresh rollout is required for the pre-fault business baseline")
    if args.qualified_common and not args.replacement_image and not args.resume:
        raise RuntimeError("A Common upgrade requires its exact replacement image")
    if args.common_wal_rotation_bytes is not None and (not args.qualified_common or args.resume):
        raise RuntimeError("Rotation changes require a fresh qualified Common rollout")
    if args.previous_images and not args.qualified_common:
        raise RuntimeError("Previous overlays require a fully qualified target Common")
    if args.repair_return and (not args.previous_images or args.resume or args.robot_traffic or args.business_mode):
        raise RuntimeError("Repair requires preceding qualified images and a separate physical rollout")
    os.umask(0o077)
    with (root.parent / ".mac-demo-fresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("A Mac Demo deployment or voter replacement is already running") from exc
        if not args.resume:
            FRESH["require_docker_space"]()
        exercise(root, generation, kind, slot, args)


def exercise(root, generation, kind, slot, args):
    release = root / "common-release.env"
    if not release.is_file():
        raise RuntimeError("This generation was not deployed with verified Common automatic recovery")
    image_meta = FRESH["env_pairs"](release)
    if not FRESH["verified_common_release"](image_meta):
        raise RuntimeError("A passed Common build is required for a real Mac voter replacement")
    client_ack_policy = FRESH["selected_client_ack_policy"](
        image_meta, image_meta.get("client_ack_policy", "STRICT_QUORUM"))
    original_common = image_meta["common_sha256"]
    qualified = None
    if args.qualified_common:
        candidate = args.qualified_common.resolve(strict=True)
        state = json.loads((candidate / "qualification/state.json").read_text())
        qualified = runpy.run_path(str(HERE / "qualify-mac-common-candidate.py"))[
            "require_complete_qualification"](candidate, Path(state["physical_result"]))
        if qualified["common_sha256"] == original_common:
            raise RuntimeError("Use the original application rollout for an unchanged Common JAR")
    common = qualified["common_sha256"] if qualified else original_common
    previous_images = previous_qualified = None
    if args.previous_images:
        previous_images, previous_qualified = runpy.run_path(str(HERE / "qualify-mac-common-candidate.py"))[
            "require_previous_common_images"](root, args.previous_images, original_common)
    # All witnesses are upgraded before the first mixed-version voter return.
    # Existing storage ownership checks remain mandatory, including read-only
    # voter subpaths. This command never replaces or grants a witness itself.
    FRESH["require_witness_runtime_storage"](root, common)
    for service in ("zookeeper", "gateway"):
        item = inspect("dc-saas-" + service)
        if not item or not item["State"]["Running"] or item["Config"]["Labels"].get("com.docker.compose.project") != generation:
            raise RuntimeError("This is not the active Mac Demo generation")
    svc = FRESH["SERVICES"][kind]
    peer = "A" if slot == "B" else "B"
    name = f"{generation}-{kind}-{slot.lower()}-hostready"
    peer_name = f"{generation}-{kind}-{peer.lower()}-hostready"
    witness_name = f"{generation}-{kind}-witness"
    prior = None
    observing_return = False
    if args.resume:
        evidence = args.resume.resolve(strict=True)
        if (evidence.parent.parent != root or evidence.name != "evidence.json"
                or not evidence.parent.name.startswith(f"ha-{kind}-{slot.lower()}-{args.fault}-")):
            raise RuntimeError("Resume requires prior local evidence from this exact active exercise")
        prior = json.loads(evidence.read_text())
        observing_return = bool(prior.get("replacement_id"))
        if observing_return and (args.replacement_image or args.hold_local):
            raise RuntimeError("An already-started return only permits observation of the existing replacement")
    plan = json.loads((root / "common" / "config-hostready" / kind / slot / "voter-launch.json").read_text())
    flags, image = plan["flags"], plan["image"]
    class_overlay = None
    if args.reviewed_class_overlay:
        if not qualified:
            raise RuntimeError("A class overlay requires a complete exact Common qualification")
        class_overlay = require_reviewed_class_overlay(
            args.reviewed_class_overlay.resolve(strict=True), svc, image, common)
    allowed = {"--name", "--network", "--restart", "--label", "--memory", "--cpus", "-e", "-v", "--mount"}
    log_options = FRESH["DOCKER_LOG_OPTIONS"]
    log_flags = set(log_options[::2])
    if (len(flags) % 2 or not all(isinstance(v, str) for v in flags)
            or flags[:2] != ["--name", name] or any(flag not in allowed | log_flags for flag in flags[::2])
            or flags[::2].count("--name") != 1 or not re.fullmatch(r"sha256:[a-f0-9]{64}", image)):
        raise RuntimeError("Unexpected recorded Mac voter launch arguments")
    recorded_logging = tuple(value for i in range(0, len(flags), 2) if flags[i] in log_flags
                             for value in flags[i:i + 2])
    if recorded_logging and recorded_logging != log_options:
        raise RuntimeError("Unexpected recorded Mac voter logging options")
    approved_overlays = set()

    def content_without_common(derived):
        # A Common-only upgrade must retain the exact application, shared
        # library, other libraries and image launch environment. Labels alone
        # cannot establish that the business code is unchanged.
        return read("docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", derived,
                    "-c", 'set -eu; cd "$1"; test -z "$(find classes ! -type f ! -type d -print)"; '
                    'find classes -type f -exec sha256sum {} +; '
                    'for f in lib/*.jar; do case "$f" in lib/com.app.common-mac-demo.jar) ;; '
                    '*) test -f "$f"; test ! -L "$f"; sha256sum "$f";; esac; done',
                    "--", f"/srv/dc/dc/{svc}").splitlines()

    base_content = {}

    def verify_overlay(derived, running_container=None, permit_gateway_overlay=False):
        if derived == image or derived in approved_overlays:
            return
        config = json.loads(read("docker", "image", "inspect", derived))[0]["Config"]
        labels = config.get("Labels") or {}
        overlay_qualification = previous_qualified if previous_images and derived == previous_images['images'][kind]['image'] else qualified
        is_common_upgrade = bool(overlay_qualification
                                 and labels.get("dc.common.jar.sha256") == overlay_qualification['common_sha256'])
        if is_common_upgrade:
            if (labels.get("dc.demo.common.upgrade.base") != image
                    or labels.get("dc.common.revision") != overlay_qualification["common_revision"]):
                raise RuntimeError("Common replacement does not identify its exact original image and qualified revision")
            original_config = json.loads(read("docker", "image", "inspect", image))[0]["Config"]
            if any(config.get(key) != original_config.get(key)
                   for key in ("Entrypoint", "Cmd", "Env", "WorkingDir", "User")):
                raise RuntimeError("Common replacement changed the original application launch environment")
            if "lines" not in base_content:
                base_content["lines"] = sorted(content_without_common(image))
            derived_content = sorted(content_without_common(derived))
            if class_overlay and derived == class_overlay["image"]:
                if labels.get("dc.demo.reviewed.application.revision") != class_overlay["source_revision"]:
                    raise RuntimeError("Class overlay source revision differs from the reviewed inventory")
                require_exact_class_changes(base_content["lines"], derived_content, class_overlay["classes"])
            elif derived_content != base_content["lines"]:
                raise RuntimeError("Common replacement changed application or non-Common library bytes")
        application_patch = (labels.get(f"dc.demo.recovery.{kind}.application.sha256")
                             or (labels.get("dc.demo.recovery.callback.sha256", "") if kind == "order" else ""))
        if (not is_common_upgrade and (labels.get("dc.demo.recovery.base") != image
                or not permit_gateway_overlay
                and not re.fullmatch("[a-f0-9]{64}", application_patch))):
            raise RuntimeError("Application overlay does not identify its exact approved base and change")
        for key, jar in (("common_sha256", "com.app.common"), ("shared_sha256", "com.app.dc")):
            expected = overlay_qualification['common_sha256'] if is_common_upgrade and key == "common_sha256" else image_meta.get(key)
            path = f"/srv/dc/dc/{svc}/lib/{jar}-mac-demo.jar"
            if running_container:
                result = read("docker", "exec", running_container, "sha256sum", path)
            else:
                result = read("docker", "run", "--rm", "--network", "none", "--entrypoint", "sha256sum", derived, path)
            if not expected or result.split()[0] != expected:
                raise RuntimeError("Application overlay changed the verified Common or shared JAR bytes")
        approved_overlays.add(derived)

    old, survivor = inspect(name), inspect(peer_name)
    for container in (name, peer_name, witness_name):
        item = old if container == name else survivor if container == peer_name else inspect(container)
        retired_input = container == name and args.resume is not None and not observing_return
        if (not item or item["State"]["Running"] == retired_input
                or container == witness_name and not qualified and item["Image"] != image
                or item["Config"]["Labels"].get("otc.mac.demo.generation") != generation
                or not retired_input and common_sha(container, svc) not in
                ({original_common, common} | ({previous_qualified['common_sha256']} if previous_qualified else set())
                 if qualified and container != witness_name else {common})):
            raise RuntimeError("All three exact Common processes must be healthy before injecting a fault")
        verify_overlay(item["Image"], None if retired_input else container)
    replacement_image = old["Image"]
    if args.replacement_image:
        replacement_image = read("docker", "image", "inspect", "-f", "{{.Id}}", args.replacement_image)
        verify_overlay(replacement_image, permit_gateway_overlay=bool(args.resume))
        if qualified:
            path = f"/srv/dc/dc/{svc}/lib/com.app.common-mac-demo.jar"
            actual = read("docker", "run", "--rm", "--network", "none", "--entrypoint", "sha256sum",
                          replacement_image, path).split()[0]
            if actual != common:
                raise RuntimeError("Common upgrade replacement does not contain the exact qualified JAR")
    if kind == "trade" and args.replacement_image:
        FRESH["verify_trade_snapshot_codec"](replacement_image)
    if args.common_wal_rotation_bytes is not None:
        budget = witness_wal_budget(root / "common/ha" / kind / "witness.properties")
        flags = with_wal_rotation(flags, args.common_wal_rotation_bytes, qualified,
                                  common_sha(peer_name, svc), budget)
    port = int(FRESH["env_pairs"](root / "demo.env")["ZOOKEEPER_PORT"])
    if not 1 <= port <= 65535:
        raise RuntimeError("Invalid active ZooKeeper port")
    ns = f"/otc/{generation}/{kind}"

    def zk(cmd, absent_path=None):
        result = subprocess.run(["docker", "exec", "-i", "dc-saas-zookeeper", "zkCli.sh", "-server", f"127.0.0.1:{port}"],
                                input=f"{cmd}\nquit\n", text=True, capture_output=True, timeout=35)
        if result.returncode == 0:
            return result.stdout
        if (absent_path is not None and result.returncode == 1
                and f"Node does not exist: {absent_path}" in result.stderr.splitlines()):
            return None
        raise RuntimeError("Active ZooKeeper CLI failed while reading the exact HA namespace")

    def manifest():
        result = zk("get " + ns + "/manifest")
        return manifest_generation(result), parse_manifest(result)

    def census():
        return manifest()[1]

    def wait_for_gateway_routes(containers, expected, seconds=90):
        generation, rows = manifest()
        if rows != expected:
            raise RuntimeError("The signed census changed before the Gateway routing check")
        marker = f"COMMON_GATEWAY_CERTIFIED_PARTITION_ROUTING_PASS service={svc} partitions=256 manifestGeneration={generation} "
        deadline = time.monotonic() + seconds
        pending = set(containers)
        while pending and time.monotonic() < deadline:
            for container in list(pending):
                logs = subprocess.run(["docker", "logs", "--since", "5m", container],
                                      capture_output=True, text=True, timeout=20, check=True)
                if marker in logs.stdout or marker in logs.stderr:
                    pending.remove(container)
            if pending:
                time.sleep(2)
        if pending or manifest() != (generation, expected):
            raise RuntimeError("Gateway did not certify the exact stable physical census")
        return generation

    def lease(member):
        path = f"{ns}/leases/{member}"
        value = zk(f"stat {path}", absent_path=path)
        if value is None:
            return None
        owner = re.findall(r"^ephemeralOwner\s*=\s*(0x[0-9a-fA-F]+)\s*$", value, re.M)
        if len(owner) != 1 or int(owner[0], 16) == 0:
            raise RuntimeError("Active voter has no unique ephemeral ZooKeeper lease")
        return int(owner[0], 16)

    def home(partition):
        return "A" if int(partition[1:]) < 128 else "B"

    def ready(row, primary, replica, policy, epoch=None):
        return (row["state"] == "READY" and row["primary"] == svc + primary and row["replica"] == svc + replica
                and row["policy"] == policy and (row["epoch"] == epoch if epoch is not None else row["epoch"] >= 2))

    initial = census()
    original_lease, survivor_lease = lease(svc + slot), lease(svc + peer)
    output = Path(tempfile.mkdtemp(prefix=f"ha-{kind}-{slot.lower()}-{args.fault}-", dir=root))
    record = {"generation": generation, "service": svc, "slot": slot, "fault": args.fault,
              "common_sha256": common, "client_ack_policy": client_ack_policy,
              "status": "NO_GO", "original_id": old["Id"], "initial": initial,
              "survivor_id": survivor["Id"], "survivor_lease": survivor_lease,
              "replacement_image": replacement_image,
              "common_wal_rotation_bytes": args.common_wal_rotation_bytes}
    if class_overlay:
        record["reviewed_class_overlay"] = class_overlay
    if prior is not None:
        if prior.get("reviewed_class_overlay") != class_overlay:
            raise RuntimeError("Resume changed the original reviewed business class inventory")
        saved_initial = prior.get("initial", {})
        saved_local = prior.get("survivor_local", {})
        late_local = (not saved_local and not prior.get("replacement_id")
                      and prior.get("failure") == "RuntimeError: Timed out waiting for Common to publish survivor_local")
        if late_local:
            # Observe the actual now-complete signed LOCAL census. The failed
            # earlier poll remains immutable and is never relabeled PASS.
            saved_local = initial
        if (any(prior.get(key) != record[key] for key in
                ("generation", "service", "slot", "fault", "common_sha256"))
                or prior.get("client_ack_policy", "STRICT_QUORUM") != client_ack_policy
                or any(key in prior and prior[key] != record[key] for key in ("survivor_id", "survivor_lease"))
                or prior.get("stage") != "failed" or prior.get("status") != "NO_GO"
                or not survivor_lease or saved_initial.keys() != initial.keys() or saved_local.keys() != initial.keys()
                or not all(ready(row, home(p), "B" if home(p) == "A" else "A", "STRICT_QUORUM")
                           and ready(saved_local[p], peer, slot, "LOCAL_DURABLE_ASYNC", row["epoch"] + 1)
                           for p, row in saved_initial.items())):
            raise RuntimeError("Previous failure is not the exact current witnessed LOCAL position")
        if observing_return:
            retired_id = prior.get("original_id", "")
            retired_original = inspect(retired_id) if re.fullmatch(r"[a-f0-9]{64}", retired_id) else None
            wait_expired = prior.get("failure") == "RuntimeError: Timed out waiting for Common to publish strict_home"
            poll_expired = prior.get("failure") == "TimeoutExpired" and not prior.get("strict_home")
            if (not (wait_expired or poll_expired)
                    or prior["replacement_id"] != old["Id"] or prior.get("replacement_image") != replacement_image
                    or old.get("RestartCount") != 0
                    or not original_lease or original_lease == survivor_lease or not retired_original
                    or retired_original["State"]["Running"]
                    or retired_original["State"]["ExitCode"] != prior.get("old_exit_code")
                    or retired_original["Config"]["Labels"].get("otc.mac.demo.generation") != generation
                    or not all(saved_local[p]["epoch"] <= row["epoch"] <= saved_initial[p]["epoch"] + 2 + (home(p) == slot)
                               for p, row in initial.items())):
                raise RuntimeError("Cannot observe an unrelated or restarted replacement")
        elif prior.get("original_id") != old["Id"] or saved_local != initial or original_lease is not None:
            raise RuntimeError("Previous failure is not the exact current witnessed LOCAL position")
        record = dict(prior, resumed_from=str(evidence), replacement_image=replacement_image,
                      survivor_id=record["survivor_id"], survivor_lease=survivor_lease,
                      survivor_local=saved_local, client_ack_policy=client_ack_policy)
        if late_local:
            record["survivor_local_observed_after_failed_poll_at"] = datetime.now().astimezone().isoformat()
        record.pop("failure", None)
        initial = saved_initial
    elif args.repair_return:
        repair = args.repair_return.resolve(strict=True)
        if (repair.name != 'evidence.json' or repair.parent.parent != root
                or not repair.parent.name.startswith(f'ha-{kind}-{slot.lower()}-{args.fault}-')):
            raise RuntimeError('Repair requires the original failed return in this exact generation')
        failed = json.loads(repair.read_text())
        retained_id = failed.get('original_id', '')
        retained = inspect(retained_id) if re.fullmatch(r'[a-f0-9]{64}', retained_id) else None
        if (not retained or retained['State']['Running']
                or retained['State']['ExitCode'] != failed.get('old_exit_code')
                or retained['Config']['Labels'].get('otc.mac.demo.generation') != generation):
            raise RuntimeError('Original retired voter changed after the failed return')
        require_repairable_strict_return(failed, initial, generation, svc, slot, args.fault,
                                        old, survivor, original_lease, survivor_lease,
                                        previous_qualified['common_sha256'])
        record['repair_of_failed_return'] = str(repair)
        record['repair_evidence_sha256'] = hashlib.sha256(repair.read_bytes()).hexdigest()
    elif not original_lease or not survivor_lease or original_lease == survivor_lease or not all(
            ready(row, home(p), "B" if home(p) == "A" else "A", "STRICT_QUORUM") for p, row in initial.items()):
        raise RuntimeError("The real cluster must start with two independent leases and all 256 Home positions strict")

    def publish(stage):
        record["stage"] = stage
        staged = output / "evidence.tmp"
        staged.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        staged.replace(output / "evidence.json")
        print(f"[mac-demo HA] {svc}{slot}: {stage}; {output}", flush=True)

    log_readers = []

    def start_fault_log(label, identifier):
        if any(reader.row['container_id'] == identifier for reader in log_readers):
            return
        try:
            log_readers.append(BoundedFaultLog(output, label, identifier))
        except (OSError, ValueError) as error:
            record.setdefault('diagnostic_capture_errors', []).append(label + ': ' + type(error).__name__)

    def wait(stage, predicate, active_id=None, observed_shard=None):
        start = time.monotonic()
        shown = -32
        while time.monotonic() - start < args.timeout:
            try:
                if active_id is not None:
                    active = inspect(active_id)
                    if not active or not active["State"]["Running"]:
                        code = None if not active else active["State"]["ExitCode"]
                        raise RuntimeError(f"Replacement exited during {stage} (exit {code}); signed recovery left in place")
                serial, rows = manifest()
            except subprocess.TimeoutExpired:
                time.sleep(2)
                continue
            passed = sum(predicate(partition, row) for partition, row in rows.items())
            # Preserve the last successful read even if later polls time out or
            # the returning voter exits. This field has no admission authority.
            record["last_partial_observation"] = {
                "stage": stage, "observed_at": utc_now().isoformat(), "manifest_generation": serial,
                "matching_partitions": passed, "partitions": rows,
            }
            if (observed_shard and "robot_partition_local" not in record
                    and predicate(observed_shard, rows[observed_shard])):
                record["robot_partition_local"] = {
                    "partition": observed_shard, "at": utc_now().isoformat(),
                    "ready_partitions": passed, **rows[observed_shard],
                }
                publish("robot_partition_local")
            if passed == 256:
                record.pop("last_partial_observation", None)
                record[stage] = rows
                record[stage + "_seconds"] = round(time.monotonic() - start, 3)
                publish(stage)
                return
            if passed >= shown + 32:
                print(f"[mac-demo HA] {svc}{slot}: {stage} {passed}/256", flush=True)
                shown = passed
            time.sleep(2)
        raise RuntimeError(f"Timed out waiting for Common to publish {stage}")

    publish("resume_existing_return" if observing_return else "resume_witnessed_local" if args.resume else "before_fault")
    retired = f"{name}-retained-{output.name.rsplit('-', 1)[-1]}"
    renamed = False
    business = None
    robot_problem = None
    order_nodes = [f"{generation}-order-{node}-hostready" for node in ("a", "b")]
    trade_nodes = [f"{generation}-trade-{node}-hostready" for node in ("a", "b")]
    utc_now = ROBOT_TRAFFIC["utc_now"]

    def robot_identity():
        robot = inspect(ROBOT_TRAFFIC["ROBOT"])
        if (not robot or not robot["State"]["Running"]
                or robot["Config"]["Labels"].get("com.docker.compose.project") != generation):
            raise RuntimeError("Expected the running Robot from this exact Mac Demo generation")
        return [robot["Id"], robot["State"]["StartedAt"], robot["RestartCount"]]

    def robot_partition(location):
        route_key = f"{location}\x1f4\x1fBTCUSDT" if kind == "order" else location
        return f"P{zlib.crc32(route_key.encode()) % 256:03d}"

    def wait_business_marker(marker, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (output / (marker + ".json")).is_file():
                return json.loads((output / (marker + ".json")).read_text())
            if business.poll() is not None:
                raise RuntimeError(f"Signed business probe exited before {marker} (exit {business.returncode})")
            time.sleep(1)
        raise RuntimeError(f"Timed out waiting for signed business checkpoint {marker}")

    try:
        start_fault_log('surviving-voter', survivor['Id'])
        start_fault_log('original-voter', old['Id'])
        start_fault_log('witness', inspect(witness_name)['Id'])
        if args.business_mode:
            with (output / "signed-business.log").open("w") as transcript:
                business = subprocess.Popen(
                    ["bash", str(HERE / "verify-mac-demo-fresh.sh"), str(root), str(output),
                     str(args.timeout + 300), args.business_mode],
                    stdout=transcript, stderr=subprocess.STDOUT)
            record["business_maker"] = wait_business_marker("business-maker", 360)
            publish("business_maker_resting")
        if not args.resume:
            observed_shard = None
            if args.robot_traffic:
                record["robot_identity"] = robot_identity()
                record["robot_before_fault"] = ROBOT_TRAFFIC["wait_traffic"](
                    order_nodes, trade_nodes, utc_now() - timedelta(minutes=3), args.robot_location,
                    prefer_location=lambda location: initial[robot_partition(location)]["primary"] == svc + slot)
                robot_location = record["robot_before_fault"]["location"]
                observed_shard = robot_partition(robot_location)
                record["robot_partition_before_fault"] = {"partition": observed_shard, **initial[observed_shard]}
                fault_started = utc_now()
                record["robot_fault_started_at"] = fault_started.isoformat()
                publish("robot_before_fault")
            if args.fault == "term":
                run("docker", "stop", "--time", "45", old["Id"], capture=True, timeout=60)
            else:
                run("docker", "kill", "--signal", "KILL", old["Id"], capture=True, timeout=15)
            stopped = inspect(old["Id"])["State"]
            record["old_exit_code"] = stopped["ExitCode"]
            record["old_finished_at"] = stopped["FinishedAt"]
            if record["old_exit_code"] not in ({0, 143} if args.fault == "term" else {137}):
                raise RuntimeError("Voter exit code does not match the requested fault")
            wait("survivor_local", lambda p, row: ready(row, peer, slot, "LOCAL_DURABLE_ASYNC", initial[p]["epoch"] + 1),
                 observed_shard=observed_shard)
        if lease(svc + slot) != (original_lease if observing_return else None) or lease(svc + peer) != survivor_lease:
            raise RuntimeError("Voter or survivor changed physical sessions")
        if args.robot_traffic:
            local_started = utc_now()
            record["robot_local_started_at"] = local_started.isoformat()
            early = record.get("robot_partition_local")
            if early and early["ready_partitions"] < 256:
                try:
                    begin = datetime.fromisoformat(early["at"])
                    quotes, requests, _, fills = ROBOT_TRAFFIC["snapshot"](
                        [peer_name] if kind == "order" else order_nodes,
                        [peer_name] if kind == "trade" else trade_nodes, begin, local_started)
                    record["robot_before_full_takeover"] = {
                        "location": robot_location, "from": early["at"], "until": local_started.isoformat(),
                        "quote_requests": sum(location == robot_location for location, _, _ in quotes),
                        "tape_requests": sum(location == robot_location for location, _ in requests),
                        "tape_execution_ids": sorted({exec_id for location, exec_id in fills
                                                      if location == robot_location}),
                    }
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    record["robot_before_full_takeover_observation_failure"] = type(exc).__name__
        business_problem = None
        if business is not None:
            try:
                record["business_local_ready_manifest"] = wait_for_gateway_routes([peer_name], record["survivor_local"])
                record["business_local_ready"] = record["survivor_local"]
                record["business_local_started_at"] = utc_now().isoformat()
                publish("business_local_ready")
                checkpoint = wait_business_marker("business-local", 240)
                maker = record["business_maker"]
                if (checkpoint.get("location") != maker.get("location")
                        or checkpoint.get("maker_client_order_id") != maker.get("client_order_id")
                        or checkpoint.get("service") != svc or checkpoint.get("slot") != slot
                        or census() != record["survivor_local"]):
                    raise RuntimeError("Business checkpoint did not use the exact witnessed LOCAL census")
                if not checkpoint.get("client_order_id") or checkpoint["client_order_id"] == maker["client_order_id"]:
                    raise RuntimeError("Order did not acknowledge the test counterorder in LOCAL")
                if kind == "trade":
                    if checkpoint.get("verified_accounts") != 2:
                        raise RuntimeError("Trade did not apply both account and position changes while LOCAL")
                    receipts = checkpoint.get("final_local_receipts", {})
                    if set(receipts) != {"maker", "taker"}:
                        raise RuntimeError("Both final LOCAL receipts must arrive before Trade replica return")
                    logs = subprocess.run(["docker", "logs", "--since", "10m", peer_name],
                                          capture_output=True, text=True, timeout=20, check=True)
                    location = re.escape(checkpoint["location"])
                    audit = re.findall(
                        rf"TRADE_LOCAL_MATCH_RECEIPT location={location} symbol=BTC003USDT "
                        r"coordinate=(P[0-9]{3})/([1-9][0-9]*)/([1-9][0-9]*) quorumDurable=false rpoRisk=true",
                        logs.stdout + logs.stderr)
                    if len(audit) != 1:
                        raise RuntimeError("Expected exactly one actual LOCAL Trade commit for the controlled match")
                    partition, epoch, sequence = audit[0]
                    if int(epoch) != record["survivor_local"][partition]["epoch"]:
                        raise RuntimeError("Trade LOCAL receipt did not match the actual witness-authorized Epoch")
                    if any(receipt.get("TradeSettlementCommit") != f"{partition}/{epoch}/{sequence}"
                           or receipt.get("TradeSettlementDurability") != "LOCAL_DURABLE_ASYNC"
                           or receipt.get("TradeSettlementQuorumDurable") is not False
                           or receipt.get("TradeSettlementRpoRisk") is not True
                           for receipt in receipts.values()):
                        raise RuntimeError("Client final receipt differs from the actual LOCAL Trade commit")
                    record["business_local_trade_coordinate"] = [partition, int(epoch), int(sequence)]
                record["business_local"] = checkpoint
                publish("business_local_observed")
            except (RuntimeError, OSError, ValueError) as exc:
                business_problem = str(exc)
                record["business_failure"] = business_problem
        if args.robot_traffic:
            try:
                baseline = record["robot_before_fault"]
                record["robot_during_takeover"] = ROBOT_TRAFFIC["traffic_continuity"](
                    [peer_name] if kind == "order" else order_nodes,
                    [peer_name] if kind == "trade" else trade_nodes,
                    robot_location, fault_started, local_started,
                    previous_quotes=baseline['quote_requests'], previous_requests=baseline['tape_requests'],
                    previous_executions=baseline['tape_execution_ids'])
                record["robot_while_local"] = ROBOT_TRAFFIC["wait_traffic"](
                    [peer_name] if kind == "order" else order_nodes,
                    [peer_name] if kind == "trade" else trade_nodes,
                    local_started, robot_location, record["survivor_local"] if kind == "trade" else None,
                    record["robot_before_fault"]["quote_requests"])
                if inspect(old["Id"])["State"]["Running"] or robot_identity() != record["robot_identity"]:
                    raise RuntimeError("Robot or faulted node changed state during the LOCAL measurement")
                publish("robot_local_observed")
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
                robot_problem = str(exc)
                record["robot_traffic_failure"] = robot_problem
        if args.hold_local:
            time.sleep(args.hold_local)
        if observing_return:
            new_id = prior["replacement_id"]
        else:
            if args.robot_traffic:
                returning_started = utc_now()
                record['robot_return_started_at'] = returning_started.isoformat()
            run("docker", "rename", old["Id"], retired, capture=True)
            renamed = True
            record["retained_restart_policy_before"] = old["HostConfig"]["RestartPolicy"]
            run("docker", "update", "--restart", "no", old["Id"], capture=True)
            new_id = read("docker", "run", "-d", *flags, replacement_image)
            record["replacement_id"] = new_id
            publish("replacement_started")
        if args.common_wal_rotation_bytes is not None:
            environment = inspect(new_id)["Config"]["Env"]
            expected_options = next(flags[i + 1] for i in range(0, len(flags), 2)
                                    if flags[i] == "-e" and flags[i + 1].startswith("JAVA_TOOL_OPTIONS="))
            if environment.count(expected_options) != 1:
                raise RuntimeError("Returning process did not retain the reviewed Common rotation options")
        start_fault_log('returning-voter', new_id)
        wait("strict_home", lambda p, row: ready(row, home(p), "B" if home(p) == "A" else "A",
                                                  "STRICT_QUORUM", initial[p]["epoch"] + 2 + (home(p) == slot)), active_id=new_id)
        new_lease = lease(svc + slot)
        new = inspect(name)
        valid_new_lease = new_lease == original_lease if observing_return else new_lease != original_lease
        if (not new_lease or not valid_new_lease or new_lease == survivor_lease or lease(svc + peer) != survivor_lease
                or not new or not new["State"]["Running"] or new.get("RestartCount") != 0
                or new["Id"] != new_id or new_id == record["original_id"]
                or new["Image"] != replacement_image or common_sha(name, svc) != common):
            raise RuntimeError("Replacement did not retain the exact identity, runtime JAR and new physical lease")
        returned = physical_hashes(name, svc, slot, peer, record["survivor_local"], record["strict_home"])
        survived = physical_hashes(peer_name, svc, peer, peer, record["survivor_local"], record["strict_home"])
        unequal = sorted(key for key in returned if returned[key] != survived[key])
        record["immutable_wal_and_snapshot_hashes"] = {"returned": returned, "survivor": survived, "unequal": unequal}
        if unequal:
            raise RuntimeError("Retired LOCAL WAL or strict recovery snapshot differs between physical voters")
        record["status"] = "COMMON_PHYSICAL_PAIRS_PASS_BUSINESS_PROOF_PENDING"
        if args.robot_traffic:
            strict_started = utc_now()
            record['robot_strict_started_at'] = strict_started.isoformat()
        if business is not None and business_problem is None:
            record["business_readback_manifest"] = wait_for_gateway_routes(
                [name, peer_name], record["strict_home"])
            record["business_readback"] = record["strict_home"]
            publish("business_readback")
            if business.wait(timeout=240) != 0:
                raise RuntimeError("Signed business probe failed after physical recovery; see signed-business.log")
            match = json.loads((output / "business-match.json").read_text())
            if match.get("location") != record["business_local"]["location"]:
                raise RuntimeError("Exact signed match evidence was not written for the controlled tenant")
            record["business_match"] = match
            minimum_epoch = match["source_epoch"] if args.business_mode == "funded" else 2
            check = HERE.parent / "tests" / "check_certified_trade_financial_cursor.py"
            for _ in range(8):
                result = subprocess.run([sys.executable, str(check), "--mysql", "dc-saas-mysql",
                                         "--min-epoch", str(minimum_epoch), "--require-predecessors"], capture_output=True, text=True, timeout=130)
                (output / "financial-cursor.json").write_text(result.stdout)
                if result.returncode == 0:
                    break
                time.sleep(3)
            else:
                raise RuntimeError("Certified SQL balances and positions did not reconcile after failover")
            record["business_mode"] = args.business_mode
            record["status"] = "COMMON_PHYSICAL_AND_SIGNED_BUSINESS_PASS_ROBOT_PROOF_PENDING"
        elif business_problem is not None:
            raise RuntimeError("Signed business probe failed during LOCAL; physical recovery was verified")
        if args.robot_traffic:
            if robot_problem:
                raise RuntimeError("Robot traffic probe failed during LOCAL; physical recovery was verified")
            previous = record["robot_before_fault"]["quote_requests"] + record["robot_while_local"]["quote_requests"]
            record["robot_during_return"] = ROBOT_TRAFFIC["traffic_continuity"](
                order_nodes, trade_nodes, robot_location, returning_started, strict_started,
                previous_quotes=previous,
                previous_requests=record['robot_before_fault']['tape_requests']
                    + record['robot_while_local']['tape_requests'],
                previous_executions=record['robot_before_fault']['tape_execution_ids']
                    + record['robot_while_local']['tape_execution_ids'])
            record["robot_after_return"] = ROBOT_TRAFFIC["wait_traffic"](
                order_nodes, trade_nodes, strict_started, robot_location, previous_quotes=previous)
            if robot_identity() != record["robot_identity"]:
                raise RuntimeError("Robot restarted during the real fault and return")
            before_ids = set(record["robot_before_fault"]["tape_execution_ids"])
            local_ids = set(record["robot_while_local"]["tape_execution_ids"])
            after_ids = set(record["robot_after_return"]["tape_execution_ids"])
            if before_ids & local_ids or (before_ids | local_ids) & after_ids:
                raise RuntimeError("A Tape execution was repeated across fault phases")
            for key in ("robot_while_local", "robot_after_return"):
                record[key]["posting_event_ids"] = ROBOT_TRAFFIC["require_posting_pairs"](record[key])
        if business is not None:
            record["status"] = "COMMON_PHYSICAL_MATCH_AND_FINANCIAL_CURSOR_PASS"
        elif args.robot_traffic:
            record["status"] = "COMMON_PHYSICAL_AND_ROBOT_TRAFFIC_PASS"
        publish("complete")
    except (Exception, KeyboardInterrupt) as exc:
        record["failure"] = type(exc).__name__ + (": "+str(exc) if isinstance(exc, RuntimeError) else "")
        publish("failed")
        if renamed and inspect(name) is None:
            run("docker", "rename", old["Id"], name, capture=True)
            FRESH["restore_container_restart_policy"](old)
            renamed = False
        raise
    finally:
        record['bounded_fault_logs_this_attempt'] = []
        for reader in log_readers:
            try:
                record['bounded_fault_logs_this_attempt'].append(reader.close())
            except (OSError, subprocess.SubprocessError) as error:
                record.setdefault('diagnostic_capture_errors', []).append(type(error).__name__)
        staged = output / 'evidence.tmp'
        staged.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
        staged.replace(output / 'evidence.json')
        if business is not None and business.poll() is None:
            try:
                business.wait(timeout=25)
            except subprocess.TimeoutExpired:
                business.terminate()
                business.wait(timeout=10)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc) if isinstance(exc, (OSError, RuntimeError)) else "Mac voter command failed; see the local evidence")

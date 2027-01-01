#!/usr/bin/env python3
"""Fresh Mac development generation, using the existing signed Common bootstrap."""
import argparse
import base64
import concurrent.futures
import fcntl
import hashlib
import json
import os
import re
import runpy
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
LOCAL = Path.home() / ".opentradingcore"
PREVIOUS = "t549-fresh-20261108-r1"
SERVICES = {"order": "OrderSvr", "trade": "TradeSvr"}
SLOTS = ("A", "B")
INFRA = ("mysql", "clickhouse", "zookeeper")
APPS = ("gateway", "loginsvr", "managersvr", "adminsvr", "mdsvr", "apssvr")
WEB_CONTAINERS = {"public-web": "dc-saas-public-web", "api-docs": "dc-saas-api-docs",
                  "web": "dc-saas-trade-web", "platform-web": "dc-saas-platform-web",
                  "tenant-web": "dc-saas-tenant-web"}
PROJECTION = "projectionsvr"
SUPPORT_IMAGES = {
    PROJECTION: ("MAC_DEMO_PROJECTION_IMAGE", "local/otc-t454-projectionsvr:common-zk-rejoin"),
    "robotsvr": ("MAC_DEMO_ROBOT_IMAGE", "local/otc-t554-robotsvr:turnover-9f25597-e3dfc3bb7904"),
    "liqsvr": ("MAC_DEMO_LIQ_IMAGE", "local/otc-t252-liqsvr:installed-image"),
}
VOLUMES = {"born": "/srv/dc/data/t549-born", "ready": "/srv/dc/data/t549-ready-v1",
           "business": "/srv/dc/data/t549-business-v1"}
HA_WITNESS = "/srv/dc/data/t554-witness"
HA_SOURCE_AUTH = "/srv/dc/data/t554-source-auth"
HA_PEER = "/srv/dc/data/t554-peer"
HA_WITNESS_SETTINGS = "/run/common-witness"
DOCKER_LOG_OPTIONS = ("--log-driver", "json-file", "--log-opt", "max-size=50m", "--log-opt", "max-file=5")
MIN_DOCKER_FREE_BYTES = 8 * 1024 ** 3
MIN_HOST_FREE_BYTES = 32 * 1024 ** 3


def run(*args, capture=False, **options):
    return subprocess.run(args, check=True, text=True, capture_output=capture, **options)


def read(*args):
    return run(*args, capture=True).stdout.strip()


def require_docker_space(min_host_free_bytes=MIN_HOST_FREE_BYTES):
    host_available = shutil.disk_usage(LOCAL).free
    if host_available < min_host_free_bytes:
        raise RuntimeError(f"Mac storage has {host_available // 1024 ** 2} MiB available; "
                           f"need at least {min_host_free_bytes // 1024 ** 3} GiB "
                           "for the selected Mac Demo operation")
    root = read("docker", "info", "--format", "{{.DockerRootDir}}")
    if not root.startswith("/"):
        raise RuntimeError("Could not identify the local Colima Docker data directory")
    blocks, block_size = map(int, read("colima", "ssh", "--", "stat", "-f", "-c", "%a %S", "--", root).split())
    available = blocks * block_size
    if available < MIN_DOCKER_FREE_BYTES:
        raise RuntimeError(f"Colima Docker storage has {available // 1024 ** 2} MiB available; "
                           f"need at least {MIN_DOCKER_FREE_BYTES // 1024 ** 3} GiB for the selected Mac Demo operation")


def restore_container_restart_policy(container):
    policy = container["HostConfig"]["RestartPolicy"]
    setting = policy["Name"] or "no"
    retries = policy.get("MaximumRetryCount", 0)
    if setting == "on-failure" and retries:
        setting += f":{retries}"
    run("docker", "update", "--restart", setting, container["Id"], capture=True)


def env_pairs(file):
    return dict(line.split("=", 1) for line in file.read_text().splitlines()
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", line))


def reserve_application_ports(config):
    """Keep fixed service listeners out of Linux's outbound port allocation."""
    ports = sorted({int(value) for key, value in config.items()
                    if key.endswith("_PORT") and re.fullmatch(r"[0-9]+", value)
                    and 0 < int(value) <= 65535})
    script = "ports = " + repr(ports) + "\n" + r'''
import os, pathlib, subprocess, tempfile
existing = subprocess.check_output(['sysctl', '-n', 'net.ipv4.ip_local_reserved_ports'], text=True).strip()
selected = set(ports)
for entry in existing.split(','):
    if not entry: continue
    bounds = list(map(int, entry.split('-')))
    if len(bounds) == 1: selected.add(bounds[0])
    elif len(bounds) == 2 and 1 <= bounds[0] <= bounds[1] <= 65535:
        selected.update(range(bounds[0], bounds[1] + 1))
    else: raise RuntimeError('Existing reserved-port configuration is invalid')
ranges = []
for port in sorted(selected):
    if ranges and port == ranges[-1][1] + 1: ranges[-1][1] = port
    else: ranges.append([port, port])
value = ','.join(str(a) if a == b else str(a) + '-' + str(b) for a, b in ranges)
target = pathlib.Path('/etc/sysctl.d/90-opentradingcore-reserved-ports.conf')
fd, temporary = tempfile.mkstemp(prefix='.otc-ports-', dir=target.parent)
try:
    with os.fdopen(fd, 'w') as output:
        output.write('net.ipv4.ip_local_reserved_ports=' + value + '\n')
        output.flush(); os.fsync(output.fileno())
    os.chmod(temporary, 0o644)
    os.replace(temporary, target)
finally:
    if os.path.exists(temporary): os.unlink(temporary)
subprocess.run(['sysctl', '-q', '-w', 'net.ipv4.ip_local_reserved_ports=' + value], check=True)
if subprocess.check_output(['sysctl', '-n', 'net.ipv4.ip_local_reserved_ports'], text=True).strip() != value:
    raise RuntimeError('Fixed service ports were not reserved')
print('APPLICATION_FIXED_PORTS_RESERVED count=' + str(len(ports)))
'''
    if sys.platform == "darwin":
        run("colima", "ssh", "--", "sudo", "-n", "python3", "-", input=script, capture=True)
    else:
        prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
        run(*prefix, "python3", "-", input=script, capture=True)


def verify_trade_snapshot_codec(image):
    """Exercise actual packaged code before stopping any process or creating a generation."""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise RuntimeError("Trade snapshot check requires an immutable image ID")
    source = REPO / "scripts/java/T554TradeSnapshotProbe.java"
    service = "/srv/dc/dc/TradeSvr"
    # Compile in tmpfs against the actual image. Keep the original state in
    # memory while reading its replacement, as happens during recovery.
    result = run("docker", "run", "--rm", "--network", "none", "--read-only",
                 "--memory", "1536m", "--cpus", "1", "--cap-drop", "ALL",
                 "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m,mode=1777",
                 "-v", str(source) + ":/T554TradeSnapshotProbe.java:ro",
                 "--entrypoint", "sh", image, "-ec",
                 'javac -proc:none -J-Xmx192m -d /tmp -cp "$1" /T554TradeSnapshotProbe.java\n'
                 'exec java -Xms32m -Xmx896m -XX:ActiveProcessorCount=2 -XX:-UsePerfData -cp "$1:/tmp" '
                 'com.app.dc.service.state.T554TradeSnapshotProbe',
                 "--", f"{service}/classes:{service}/lib/*", capture=True, timeout=120)
    if result.stdout.strip() != "T554_TRADE_SNAPSHOT_265000_RECEIPTS_RESTORED_PASS":
        raise RuntimeError("Trade candidate lacks verified large snapshot recovery")
    print(result.stdout.strip(), image, flush=True)


def verified_robot_image(images, previous, funded, override=None):
    """Never silently carry an old funded Robot into a new deployment."""
    pinned = images.get("MAC_DEMO_ROBOT_IMAGE")
    if override and pinned and override != pinned:
        raise RuntimeError("Robot deployment override conflicts with the build")
    image = pinned or override or previous
    if not funded:
        return image
    digest = images.get("robot_revision", "")
    if not pinned or not re.fullmatch(r"sha256:[0-9a-f]{64}", pinned) or not re.fullmatch(r"[0-9a-f]{40}", digest):
        raise RuntimeError("Funded simulation requires a pinned, tested Robot image and source revision")
    actual = read("docker", "image", "inspect", "-f",
                  '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}} '
                  '{{index .Config.Labels "dc.simulation.funded-maker"}}', pinned)
    if actual != f"{pinned} {digest} 1":
        raise RuntimeError("Robot image lacks the reviewed funded-account limits")
    return pinned


def verified_bootstrap_jars(build, images):
    directory = build / "order/image/lib"
    jars = sorted(path for path in directory.glob("*.jar")
                  if path.name.startswith(("com.app.common-", "com.app.dc-")))
    expected = {"com.app.common-mac-demo.jar": images["common_sha256"],
                "com.app.dc-mac-demo.jar": images["shared_sha256"]}
    if (set(path.name for path in jars) != set(expected)
            or any(path.is_symlink() or not path.is_file()
                   or hashlib.sha256(path.read_bytes()).hexdigest() != expected[path.name] for path in jars)):
        raise RuntimeError("Bootstrap libraries differ from the qualified Common and shared images")
    return jars


def verified_common_release(images):
    status, result = images.get("common_fault_verification"), images.get("common_fault_result")
    if status is None and result is None:
        return False
    if status != "PASS" or not result or not Path(result).is_absolute():
        raise RuntimeError("Expected the exact passed Common fault verification directory")
    evidence = Path(result)
    identity = env_pairs(evidence / "candidate.env")
    transcript = (evidence / "failover.log").read_bytes()
    seal = json.loads((evidence / "verification.seal.json").read_text())
    if ((evidence / "status").read_text().strip() != "PASS"
            or identity.get("common_revision") != images.get("common_revision")
            or identity.get("common_sha256") != images.get("common_sha256")
            or seal.get("common_revision") != images.get("common_revision")
            or seal.get("common_sha256") != images.get("common_sha256")
            or seal.get("transcript_sha256") != hashlib.sha256(transcript).hexdigest()
            or seal.get("both_directions_and_repeated_home") is not True
            or (images.get("common_interrupted_rearm_verified") == "true"
                and (seal.get("interrupted_local_rearm") is not True
                     or transcript.splitlines().count(
                         b"T554_INTERRUPTED_LOCAL_TO_STRICT_SIGNED_STAGE_RESUMED_PASS") != 1))
            or hashlib.sha256((evidence / "common.jar").read_bytes()).hexdigest() != images["common_sha256"]
            or b"OK (1 test)" not in transcript.splitlines()):
        raise RuntimeError("Common physical fault evidence does not match this image build")
    return True


def selected_client_ack_policy(images, selected):
    if selected not in ("STRICT_QUORUM", "LOCAL_DURABLE_ASYNC"):
        raise ValueError("Expected STRICT_QUORUM or LOCAL_DURABLE_ASYNC client confirmation")
    if selected == "LOCAL_DURABLE_ASYNC":
        if not verified_common_release(images):
            raise RuntimeError("Normal asynchronous confirmation requires exact Common physical verification")
        seal = json.loads((Path(images["common_fault_result"]) / "verification.seal.json").read_text())
        scenarios = {"normal-dual-async", "normal-dual-async-primary-kill", "normal-dual-async-backup-expiry"}
        pending = seal.get("normal_dual_async_max_pending_per_partition")
        if pending == 64:
            scenarios.add("normal-dual-async-pipeline-64")
        pipeline_proved = pending == 1 or (pending == 64
                and seal.get("normal_dual_async_pipeline_physical_proof") is True)
        if (seal.get("normal_dual_async") is not True
                or not pipeline_proved
                or seal.get("normal_dual_async_recovery_head") != "backup_certified_committed"
                or not scenarios <= seal.get("live_poison_recovery_evidence", {}).keys()):
            raise RuntimeError("Common verification is missing normal asynchronous recovery evidence")
    return selected


def client_ack_environment(original, selected):
    if selected not in ("STRICT_QUORUM", "LOCAL_DURABLE_ASYNC"):
        raise ValueError("Unknown Common client confirmation policy")
    property_name = "common.certified.clientAckPolicy"
    option = r"-Dcommon\.certified\.clientAckPolicy"
    pattern = re.compile(r"(?<!\S)(?:\"" + option + r"(?:=[^\"]*)?\"|'" + option
                         + r"(?:=[^']*)?'|" + option
                         + r"(?:=(?:\"[^\"]*\"|'[^']*'|[^\s\"']*))?)(?=\s|$)")
    forwarded = []
    tool_options = ""
    for entry in original:
        key, value = entry.split("=", 1)
        if key not in {"JAVA_OPTS", "EXTRA_JAVA_OPTS", "JAVA_TOOL_OPTIONS", "MAIN_CLASS", "SERVICE_NAME", "APP_ARGS"}:
            continue
        if key in {"JAVA_OPTS", "EXTRA_JAVA_OPTS", "JAVA_TOOL_OPTIONS"}:
            value = pattern.sub("", value).strip()
            if property_name in value:
                raise RuntimeError("Inherited Common client confirmation option has ambiguous quoting")
        if key == "JAVA_TOOL_OPTIONS":
            tool_options = value
        else:
            forwarded.append(key + "=" + value)
    forwarded.append("JAVA_TOOL_OPTIONS=" + (tool_options + " -D" + property_name + "=" + selected).strip())
    return forwarded


def gc_observation_environment(entries):
    """Bounded Java 8 pause logs for the service launcher only."""
    values = dict(entry.split("=", 1) for entry in entries)
    options = " ".join(values.get(key, "") for key in
                       ("JAVA_OPTS", "EXTRA_JAVA_OPTS", "JAVA_TOOL_OPTIONS"))
    if re.search(r"(?:-Xloggc:|-XX:[+-](?:PrintGC|UseGCLogFileRotation)|-XX:(?:GCLogFileSize|NumberOfGCLogFiles)=)",
                 options):
        return list(entries)  # Preserve an explicitly configured GC observer.
    flags = ("-Xloggc:/srv/dc/log/jvm-gc.log -XX:+PrintGCDetails "
             "-XX:+PrintGCDateStamps -XX:+PrintGCApplicationStoppedTime "
             "-XX:+UseGCLogFileRotation -XX:NumberOfGCLogFiles=5 -XX:GCLogFileSize=10M")
    # JAVA_TOOL_OPTIONS also applies to jcmd/jstat. Use the existing service
    # entrypoint's EXTRA_JAVA_OPTS so diagnostic children cannot overwrite
    # the main JVM's evidence. Heap and GC algorithm are unchanged.
    updated = [entry for entry in entries if not entry.startswith("EXTRA_JAVA_OPTS=")]
    updated.append("EXTRA_JAVA_OPTS=" + (values.get("EXTRA_JAVA_OPTS", "") + " " + flags).strip())
    return updated


def low_pause_gc_environment(entries):
    """Use Java 8 G1 for new core voters unless an operator chose a collector."""
    values = dict(entry.split('=', 1) for entry in entries)
    options = ' '.join(values.get(key, '') for key in
                       ('JAVA_OPTS', 'EXTRA_JAVA_OPTS', 'JAVA_TOOL_OPTIONS'))
    if re.search(r'-XX:[+-]Use(?:G1|Parallel|ParallelOld|Serial|ConcMarkSweep|Z|Shenandoah|Epsilon)GC(?:\s|$)', options):
        return list(entries)
    flags = '-XX:+UseG1GC'
    if not re.search(r'-XX:MaxGCPauseMillis=', options):
        flags += ' -XX:MaxGCPauseMillis=10'
    updated = [entry for entry in entries if not entry.startswith('EXTRA_JAVA_OPTS=')]
    updated.append('EXTRA_JAVA_OPTS=' + (values.get('EXTRA_JAVA_OPTS', '') + ' ' + flags).strip())
    return updated


def update_properties(content, values):
    for key, value in values.items():
        content = re.sub(rf"^{re.escape(key)}=.*(?:\n|$)", "", content, flags=re.M)
        content = content.rstrip("\n") + f"\n{key}={value}\n"
    return content


WAL_HOURS_KEY = "common.strict.wal.archiveRetentionHours"


def wal_retention_hours(path=None):
    if path is None:
        path = REPO / "config/simulation-common/wal-retention.properties"
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if len(lines) == 1:
        key, sep, hours = lines[0].partition("=")
        hours = hours.strip()
        if (sep and key.strip() == WAL_HOURS_KEY and re.fullmatch(r"[1-9][0-9]{0,12}", hours)
                and int(hours) <= (2**63 - 1) // 3600000):
            return hours
    raise ValueError(f"{path} requires exactly one positive, whole-hour {WAL_HOURS_KEY}")


def common_replication_settings(kind, slot, phase, archive_hours=None):
    if kind not in SERVICES or slot not in SLOTS or phase not in (
            "birth", "install", "home", "stage", "hostready"):
        raise ValueError("Expected one actual Mac Common voter and bootstrap phase")
    base = (28220 if phase == "hostready" else 28120) + (2 if kind == "trade" else 0)
    service = SERVICES[kind]
    prefix = kind + ".common.nodeRuntime."
    values = {
        prefix + "bindPort": str(base + (slot == "B")),
        prefix + "nettyPeers": f"{service}A@127.0.0.1:{base},{service}B@127.0.0.1:{base + 1}",
    }
    if phase == "hostready":
        values[WAL_HOURS_KEY] = wal_retention_hours() if archive_hours is None else archive_hours
    return values


def require_common_replication_ports(phase, additional_ports=()):
    ports = sorted(int(common_replication_settings(kind, slot, phase)[kind + ".common.nodeRuntime.bindPort"])
                   for kind in SERVICES for slot in SLOTS)
    ports.extend(additional_ports)
    # Probe in the same VM network namespace as the physical voters. The
    # bootstrap and runtime endpoints stay below the VM ephemeral range.
    script = "import pathlib, socket\nports = " + repr(ports) + "\n" + """
low, high = map(int, pathlib.Path('/proc/sys/net/ipv4/ip_local_port_range').read_text().split())
sockets = []
try:
    for port in ports:
        if low <= port <= high:
            raise RuntimeError('Listener port overlaps the VM ephemeral range: ' + str(port))
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sockets.append(probe)
        try:
            probe.bind(('0.0.0.0', port))
        except OSError as error:
            raise RuntimeError('Listener endpoint is occupied: ' + str(port)) from error
finally:
    for probe in sockets:
        probe.close()
print('COMMON_INTERNAL_ENDPOINTS_AVAILABLE ' + ','.join(map(str, ports)))
"""
    if sys.platform.startswith("linux"):
        run(sys.executable, "-", input=script, capture=True)
    elif read("docker", "context", "show") == "colima":
        run("colima", "ssh", "--", "python3", "-", input=script, capture=True)
    else:
        raise RuntimeError("Select the local Colima Docker context to verify macOS voter ports")


def owned_mount(volume, subpath, target, read_only=False):
    if any("," in str(value) for value in (volume, subpath, target)):
        raise RuntimeError("Invalid character in Common volume mount")
    return ["--mount", f"type=volume,source={volume},target={target},volume-subpath={subpath}"
            + (",readonly" if read_only else "")]


def require_witness_runtime_storage(root, common_sha256):
    """Docker's flattened Mounts omits VolumeOptions.Subpath; inspect both views."""
    expected = common_sha256 if isinstance(common_sha256, dict) else {
        kind: common_sha256 for kind in SERVICES}
    if (set(expected) != set(SERVICES)
            or any(not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value)
                   for value in expected.values())):
        raise RuntimeError("Expected exact Common identities for both witnesses")
    names = [root.name + "-" + kind + "-witness" for kind in SERVICES]
    witnesses = json.loads(read("docker", "inspect", *names))
    if len(witnesses) != len(names):
        raise RuntimeError("Missing Common witness before fault or capacity verification")
    for (kind, service), name, witness in zip(SERVICES.items(), names, witnesses):
        if (witness["Name"] != "/" + name or not witness["State"]["Running"]
                or witness["Config"]["Labels"].get("dc.common.jar.sha256") != expected[kind]):
            raise RuntimeError("Witness runtime identity differs from the qualified Common release")
        configured = witness["HostConfig"].get("Mounts") or []
        actual = witness["Mounts"]
        for slot in SLOTS:
            target = "/srv/dc/data/t554-voter-" + slot.lower()
            settings = [m for m in configured if m.get("Target") == target]
            visible = [m for m in actual if m.get("Destination") == target]
            if (len(settings) != 1 or len(visible) != 1
                    or settings[0].get("Type") != "volume"
                    or settings[0].get("Source") != root.name + "-ready"
                    or settings[0].get("ReadOnly") is not True
                    or (settings[0].get("VolumeOptions") or {}).get("Subpath") != service + "/" + service + slot
                    or visible[0].get("Type") != "volume"
                    or visible[0].get("Name") != root.name + "-ready" or visible[0].get("RW") is not False):
                raise RuntimeError("Witness original read-only voter volume subpath differs: " + kind + "/" + slot)


def prepare_voter_runtime_storage(generation, kind, slot, image):
    volume = f"{generation}-{kind}-{slot.lower()}-runtime"
    # The existing entrypoint links each service's data/log to these roots.
    paths = {"data": "/srv/dc/data", "log": "/srv/dc/log"}
    run("docker", "volume", "create", "--label", f"otc.mac.demo.generation={generation}", volume,
        capture=True)
    run("docker", "run", "--rm", "--network", "none", "--entrypoint", "mkdir", "--mount",
        f"type=volume,source={volume},target=/runtime,volume-nocopy", image, "-p",
        *(f"/runtime/{path}" for path in paths), capture=True)
    return [argument for path, target in paths.items()
            for argument in owned_mount(volume, path, target)]


def bounded_application_logging(content):
    # Caller class/line lookup builds a stack trace for every ordinary log
    # message while Log4j holds its appender lock. Logger names retain the
    # source category without that work; message text and levels stay intact.
    content = re.sub(r"^(log4j\.appender\.[^.]+\.layout\.ConversionPattern\s*=.*)$",
                     lambda line: line.group(1).replace("%C{1}:%L", "%c{1}"),
                     content, flags=re.M)
    appender = re.compile(r"^log4j\.appender\.file\s*=\s*(\S+)\s*$", re.M)
    matches = list(appender.finditer(content))
    supported = {"org.apache.log4j." + name for name in
                 ("FileAppender", "DailyRollingFileAppender", "RollingFileAppender")}
    if len(matches) != 1 or matches[0].group(1) not in supported:
        raise RuntimeError("Expected one supported application file logger")
    content = appender.sub("log4j.appender.file=org.apache.log4j.RollingFileAppender", content)
    content = re.sub(r"^log4j\.appender\.file\.(?:DatePattern|MaxFileSize|MaxBackupIndex)\s*=.*\n?",
                     "", content, flags=re.M)
    return (content.rstrip("\n") + "\nlog4j.appender.file.MaxFileSize=50MB\n"
            "log4j.appender.file.MaxBackupIndex=5\n")


def configured_core_logging(image_content, deployment_content, tape_audit=False):
    # Physical voters mount config-hostready, rather than the application's
    # control/overrides directory. Carry over its explicit logger policies;
    # keep the image's file paths and the Common lifecycle messages intact.
    content = bounded_application_logging(image_content)
    for line in deployment_content.splitlines():
        match = re.fullmatch(r"\s*(log4j\.logger\.[^=\s]+)\s*=\s*(\S.*?)\s*", line)
        if match:
            key, value = match.groups()
            content = re.sub(rf"^{re.escape(key)}\s*=.*(?:\n|$)", "", content, flags=re.M)
            content = content.rstrip("\n") + f"\n{key}={value}\n"
    # Old Order images supply Tape evidence through the general transport.
    # New ones emit only the observed IOC execution under a dedicated logger.
    transport_level = 'WARN' if tape_audit else 'INFO'
    for name,level in (('com.app.dc.handler.UpdateOrderHandler','INFO'),
                       ('com.gw.common.utils',transport_level),
                       ('com.gw.common.utils.GwServerResource',transport_level),
                       ('com.gw.common.utils.BaseApi','WARN'),
                       ('com.app.dc.service.publish.TapeExecution','DEBUG' if tape_audit else 'OFF')):
        key='log4j.logger.'+name
        content=re.sub(rf"^{re.escape(key)}\s*=.*(?:\n|$)","",content,flags=re.M)
        content=content.rstrip('\n')+f'\n{key}={level}\n'
    return content


def rotate_recovery_rsa_keys(configuration_root):
    """Keep legacy recovery peer relationships while giving each generation fresh keys."""
    field = re.compile(
        r"^((?:order|trade)\.cluster\.recovery\.(?:head\.rsaPrivateKeyBase64|"
        r"read\.readerPublicKeyBase64|replica\.autoWarm\.(?:readerRsaPrivateKeyBase64|"
        r"sourcePublicKeyBase64)))=([A-Za-z0-9+/=]+)$", re.M)
    files = {path: path.read_text() for path in sorted(configuration_root.rglob("*.properties"))
             if path.is_file()}
    private_values = {match.group(2) for text in files.values() for match in field.finditer(text)
                      if match.group(1).endswith("PrivateKeyBase64")}
    replacements, rotations = {}, {}
    for encoded in sorted(private_values):
        public = subprocess.run(["openssl", "pkey", "-inform", "DER", "-pubout", "-outform", "DER"],
                                input=base64.b64decode(encoded, validate=True), capture_output=True,
                                check=True, timeout=30).stdout
        previous = hashlib.sha256(public).hexdigest()
        if previous not in rotations:
            pem = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
                                 capture_output=True, check=True, timeout=30).stdout
            private = subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-outform", "DER"],
                                     input=pem, capture_output=True, check=True, timeout=30).stdout
            fresh_public = subprocess.run(["openssl", "pkey", "-pubout", "-outform", "DER"],
                                          input=pem, capture_output=True, check=True, timeout=30).stdout
            rotations[previous] = (base64.b64encode(private).decode(), base64.b64encode(fresh_public).decode())
        replacements[encoded] = rotations[previous][0]

    def replace(match):
        key, encoded = match.groups()
        if key.endswith("PrivateKeyBase64"):
            updated = replacements.get(encoded)
            if updated is None:
                raise RuntimeError("Recovery private-key rotation mapping is incomplete")
        else:
            previous = hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest()
            pair = rotations.get(previous)
            updated = pair[1] if pair else encoded
        return key + "=" + updated

    for path, text in files.items():
        updated = field.sub(replace, text)
        if updated != text:
            path.write_text(updated)
    return [{"previous_public_sha256": previous,
             "current_public_sha256": hashlib.sha256(base64.b64decode(pair[1])).hexdigest()}
            for previous, pair in sorted(rotations.items())]


def verified_trading_web_image(reference):
    """Use the same immutable image for the restore check and Compose."""
    image = read("docker", "image", "inspect", "--format", "{{.Id}}", reference)
    revision = read("docker", "image", "inspect", "--format",
                    '{{index .Config.Labels "org.opencontainers.image.revision"}}', image)
    locks = json.loads((REPO / "config/public-simulation-web.json").read_text())
    if revision != locks["revision"]:
        raise RuntimeError("Trading Web is missing the reviewed release; set trade_web_IMAGE in images.env")
    for name, expected in locks["manuals"].items():
        result = read("docker", "run", "--rm", "--network", "none", "--entrypoint", "sha256sum",
                      image, "/usr/share/nginx/html/help/" + name)
        if result.split()[0] != expected:
            raise RuntimeError("Trading Web guide differs from the reviewed release: " + name)
    return image


def new_demo_signers(out):
    """Create new physical signer material; the Common template supplies only the aliases."""
    root = out / "common" / "physical-signers"
    (root / "public").mkdir(parents=True)
    for slot in (*SLOTS, "C"):
        private = root / slot.lower()
        pem = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
                             check=True, capture_output=True).stdout
        if slot in SLOTS:
            private.mkdir()
            subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-outform", "DER",
                            "-out", str(private / "node.pk8")], input=pem, check=True, capture_output=True)
        subprocess.run(["openssl", "pkey", "-pubout", "-outform", "DER",
                        "-out", str(root / "public" / f"CommonHaDemo{slot}.pub.der")],
                       input=pem, check=True, capture_output=True)
    return root


def provision_control_identities(out):
    keys = {name: secrets.token_hex(32) for name in
            ("bootstrap", "order", "trade", "order-reader", "trade-reader")}
    with open(out / "install-control.properties", "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
        f.writelines(f"{key}={value}\n" for key, value in keys.items())
    return keys


def bind_witness_origins(output, roots):
    rows = re.findall(r"^T554_PROTECTED_COMMON_ORIGIN (order|trade) ([1-9][0-9]*)$", output, re.M)
    if len(rows) != len(SERVICES) or set(dict(rows)) != set(SERVICES):
        raise RuntimeError("Fresh installation did not attest both original manifests")
    for kind, origin in rows:
        file = roots[kind] / "witness.properties"
        file.write_text(update_properties(file.read_text(), {"zk.manifestCreationZxid": origin}))
    return {kind: int(origin) for kind, origin in rows}


def configure_common_witness(config_root, kind, namespace, zk_port, reader_secret=None):
    service = SERVICES[kind]
    runtime_key = f"{kind}.common.nodeRuntime."
    properties = [dict(line.split("=", 1) for line in
                       (config_root / "config-hostready" / kind / slot / "application.properties").read_text().splitlines()
                       if re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*=", line)) for slot in SLOTS]

    def member_value(key, slot):
        a, b = (item[runtime_key + key] for item in properties)
        if a != b:
            raise RuntimeError(f"{service} disagrees on Common physical members: {key}")
        entries = a.split(",")
        if len(entries) != 2 or any(not re.fullmatch(r"[A-Za-z0-9]+@[A-Za-z0-9_.-]+", entry) for entry in entries):
            raise RuntimeError(f"Invalid {service} Common physical members: {key}")
        members = dict(entry.split("@", 1) for entry in entries)
        if set(members) != {service + s for s in SLOTS} or len(set(members.values())) != 2:
            raise RuntimeError(f"Expected distinct {service} A/B physical identities")
        return members[service + slot]

    root = config_root / "ha" / kind
    for path in (root / "identity", root / "public", root / "source-auth"):
        path.mkdir(parents=True)
    pem = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
                         check=True, capture_output=True).stdout
    subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-outform", "DER", "-out",
                    str(root / "identity/witness.pk8")], input=pem, capture_output=True, check=True)
    subprocess.run(["openssl", "pkey", "-pubout", "-outform", "DER", "-out",
                    str(root / "public/witness.pub.der")], input=pem, capture_output=True, check=True)
    for slot in SLOTS:
        (root / "source-auth" / f"{service}{slot}.hmac").write_text(secrets.token_hex(32) + "\n")
    values = {
        "service": service, "namespace": f"{namespace}/{kind}", "birth.root": VOLUMES["born"],
        "birth.signer": service + "A", "witness.node": service + "Witness",
        "witness.privateKey": f"{HA_WITNESS_SETTINGS}/identity/witness.pk8",
        "witness.publicKey": f"{HA_WITNESS}/witness.pub.der", "receipt.root": f"{HA_WITNESS}/receipts",
        "zk.hosts": f"127.0.0.1:{zk_port}", "wal.maxBytes": 8 * 1024 ** 3, "pollMillis": 250,
    }
    if reader_secret is not None:
        values.update({"zk.username": "t554-" + kind + "-reader", "zk.password": reader_secret})
    for slot, props in zip(SLOTS, properties):
        node = service + slot
        prefix = f"voter.{slot.lower()}."
        node_root = f"/srv/dc/data/t554-voter-{slot.lower()}"
        expected_data = f"{VOLUMES['ready']}/{service}/{node}"
        if props[runtime_key + "dataRoot"] != expected_data or props[runtime_key + "freshE1.birthRoot"] != VOLUMES["born"]:
            raise RuntimeError(f"Unexpected signed data or birth root for {node}")
        values.update({prefix + key: value for key, value in {
            "node": node, "host": member_value("physicalHosts", slot),
            "publicKey": f"/public/{member_value('rsaAliases', slot)}.pub.der", "data": node_root,
            "stages": f"{node_root}/recovery-stages", "installs": f"{node_root}/recovery-installs",
            "snapshots": f"{node_root}/replica-snapshots",
            "snapshotMaxBytes": int(props.get(runtime_key + "snapshotMaxBytes", "67108864")),
        }.items()})
    (root / "witness.properties").write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    return root


def report(message):
    print(f"[mac-demo] {message}", flush=True)


def trade_web_upstreams(content, http_port, websocket_port):
    routes = {"= /api": http_port, "^~ /httpapi": http_port, "^~ /gateway": websocket_port}
    for route, port in routes.items():
        if not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ValueError("Invalid Mac Demo Gateway port")
        pattern = (
            r"(?m)^([ \t]*location " + re.escape(route) + r" \{[^{}]*?"
            r"\bproxy_pass )http://(?:127\.0\.0\.1:\d+|"
            r"\$\{GATEWAY_HOST\}:\$\{GATEWAY_(?:HTTP|WS)_PORT\});"
        )
        content, count = re.subn(pattern, rf"\g<1>http://127.0.0.1:{port};", content)
        if count != 1:
            raise RuntimeError(f"Expected one Trade Web Gateway upstream for {route}")
    return content


def sync_trade_web_gateway(generation, config):
    if read("docker", "inspect", "-f", '{{index .Config.Labels "com.docker.compose.project"}}',
            "dc-saas-gateway") != generation:
        raise RuntimeError("Cannot bind Trade Web to an inactive Mac Demo")
    web = "dc-saas-trade-web"
    if web not in read("docker", "ps", "--format", "{{.Names}}").splitlines():
        return
    template = "/etc/nginx/templates/default.conf.template"
    rendered = "/etc/nginx/conf.d/default.conf"
    http_port, websocket_port = config["GW_HTTP_PORT"], config["GW_WEBSOCKET_PORT"]
    original = {path: read("docker", "exec", web, "cat", path) + "\n" for path in (template, rendered)}
    desired = {path: trade_web_upstreams(content, http_port, websocket_port)
               for path, content in original.items()}
    # The retained Web container can still carry the previous environment.
    # Update its template so nginx startup keeps using the active Gateway.
    env = read("docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", web).splitlines()
    if all(setting in env for setting in ("GATEWAY_HOST=127.0.0.1",
           f"GATEWAY_HTTP_PORT={http_port}", f"GATEWAY_WS_PORT={websocket_port}")):
        desired[template] = original[template]

    def install(path, content):
        run("docker", "exec", "-i", web, "sh", "-ec",
            'next=$(mktemp "$1.t554.XXXXXX"); trap \'rm -f "$next"\' EXIT; '
            'cat > "$next"; chmod 644 "$next"; mv "$next" "$1"',
            "--", path, input=content, capture=True)

    changed = []
    try:
        for path, content in desired.items():
            if content != original[path]:
                install(path, content)
                changed.append(path)
        if rendered in changed:
            run("docker", "exec", web, "nginx", "-t", capture=True)
            run("docker", "exec", web, "nginx", "-s", "reload", capture=True)
    except (OSError, subprocess.SubprocessError):
        for path in reversed(changed):
            install(path, original[path])
        raise
    report(f"Trade Web Gateway routes set to {http_port}/{websocket_port}")


def until(predicate, description, timeout=180):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(2)
    raise RuntimeError(f"Timed out: {description}")


def retired_reference(pairs, automatic_common):
    active_projects = read("docker", "inspect", "-f", '{{index .Config.Labels "com.docker.compose.project"}}',
                           "dc-saas-gateway", "dc-saas-mysql").splitlines()
    mac_projects = {project for project in active_projects if re.fullmatch(r"mac-demo-[0-9]{8}-[0-9]{6}", project)}
    active_generation = None
    if mac_projects:
        if len(active_projects) != 2 or active_projects[0] != active_projects[1]:
            raise RuntimeError("Gateway and MySQL disagree on the active Mac Demo generation")
        active_generation = active_projects[0]
        # The stopped voter's launch and signer mounts still belong to this
        # generation. Preserve it without borrowing an unrelated running node.
        old_core = {(kind, slot): f"{active_generation}-{kind}-{slot.lower()}-hostready" for kind, slot in pairs}
    else:
        running = read("docker", "ps", "--format", "{{.Names}}").splitlines()
        old_core = {}
        for kind, slot in pairs:
            suffix = f"-{kind}-{slot.lower()}-hostready"
            found = [name for name in running if name == "otc-t549" + suffix
                     or (name.endswith(suffix) and re.fullmatch(r"mac-demo-[0-9]{8}-[0-9]{6}", name[:-len(suffix)]))]
            if len(found) != 1:
                raise RuntimeError(f"Expected exactly one active {kind}/{slot} Mac Demo voter")
            old_core[kind, slot] = found[0]
    old_core_names = list(old_core.values())
    old_names = [f"dc-saas-{name}" for name in (*INFRA, *APPS)] + old_core_names
    all_names = set(read("docker", "ps", "-a", "--format", "{{.Names}}").splitlines())
    old_witness_names = []
    for kind in SERVICES:
        name = old_core[kind, "A"][:-len(f"-{kind}-a-hostready")] + f"-{kind}-witness"
        if name in all_names:
            old_witness_names.append(name)
    old_names.extend(old_witness_names)
    support_names = [f"dc-saas-{name}" for name in SUPPORT_IMAGES
                     if subprocess.run(["docker", "inspect", f"dc-saas-{name}"],
                                       capture_output=True).returncode == 0]
    old_names.extend(support_names)
    old = {item["Name"].lstrip("/"): item for item in json.loads(read("docker", "inspect", *old_names))}
    if any(not old[f"dc-saas-{name}"]["State"]["Running"] for name in (*INFRA, *APPS)):
        raise RuntimeError("Expected the reviewed active Mac Demo containers")
    running_old_core = [name for name in old_core_names if old[name]["State"]["Running"]]
    if active_generation:
        # A failed development voter can be between supervisor attempts.
        # Only an exact physically verified replacement may retire that
        # restarting state; its original ID, policy and volumes remain saved.
        retained_states = ("running", "exited", "restarting") if automatic_common else ("running", "exited")
        if any(old[name]["Config"]["Labels"].get("otc.mac.demo.generation") != active_generation
               or old[name]["State"]["Status"] not in retained_states for name in old_core_names):
            raise RuntimeError("Expected the exact active generation's two retained voters per service")
        # An exact physically verified replacement can start from a failed Demo.
        # Retain the failed voters and their volumes as the original rollback state.
        if not automatic_common and any(not any(old_core[kind, slot] in running_old_core for slot in SLOTS)
                                        for kind in SERVICES):
            raise RuntimeError("Recovering a fully stopped service requires a physically verified Common release")
    if not active_generation and len(running_old_core) != len(old_core_names):
        raise RuntimeError("Expected all reviewed legacy Mac Demo voters to be running")
    running_support = [name for name in support_names if old[name]["State"]["Running"]]
    running_old_witnesses = [name for name in old_witness_names if old[name]["State"]["Running"]]
    return old, old_core, old_names, running_old_core, running_old_witnesses, running_support


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", help="New absolute run directory")
    parser.add_argument("build", type=Path, help="Directory from build-mac-demo-core.sh")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--common-wal-rotation-bytes", type=int,
                        help="Enable physically qualified Common WAL rotation on both fresh voters")
    parser.add_argument("--order-idempotency-max-entries", type=int,
                        help="Order node request-ID capacity; size for both sides after takeover and at least 24 hours")
    parser.add_argument("--verify-business", action="store_true", help="Verify the new Demo before releasing rollback")
    for kind in SERVICES:
        parser.add_argument(f"--{kind}-memory-mib", nargs=2, type=int, metavar=("HEAP", "CONTAINER"),
                            help=f"{kind.title()} runtime Java heap and container limit in MiB")
    parser.add_argument("--template", type=Path, default=LOCAL / "t549-fresh-business-demo")
    parser.add_argument("--empty-reference", type=Path,
                        help="Protected image and launch reference captured from the retired local Demo")
    args = parser.parse_args()
    archive_hours = wal_retention_hours()
    if (args.order_idempotency_max_entries is not None
            and not 1 <= args.order_idempotency_max_entries <= 2147483647):
        parser.error("Order request-ID capacity must be a positive Java integer")
    memory_settings = {kind: getattr(args, f"{kind}_memory_mib") for kind in SERVICES}
    for kind, limits in memory_settings.items():
        if limits and not 0 < limits[0] < limits[1]:
            parser.error(f"{kind.title()} container memory must exceed the positive Java heap size")
    out = Path(args.run)
    if (not out.is_absolute() or out.exists() or not re.fullmatch(r"mac-demo-[a-z0-9-]+", out.name)
            or read("uname", "-s") != "Darwin" or read("docker", "context", "show") != "colima"):
        raise RuntimeError("Use a new mac-demo-* directory on the local Colima context")
    generation = out.name
    namespace = "/otc/" + generation
    os.umask(0o077)
    lock = (LOCAL / ".mac-demo-fresh.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise RuntimeError("Another Mac Demo deployment is in progress") from exc
    if args.apply:
        require_docker_space()
    for key in (*VOLUMES, *(f"{kind}-witness" for kind in SERVICES)):
        probe = subprocess.run(["docker", "volume", "inspect", f"{generation}-{key}"],
                               capture_output=True)
        if probe.returncode == 0:
            raise RuntimeError(f"Existing storage for {generation}; choose a new generation")
    if read("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={generation}"):
        raise RuntimeError(f"Existing Compose project for {generation}")
    bootstrap = args.template / "common-bootstrap"
    images = env_pairs(args.build / "images.env")
    automatic_common = verified_common_release(images)
    if automatic_common:
        seal = Path(images["common_fault_result"]) / "verification.seal.json"
        verified = json.loads(seal.read_text())
        if verified.get("protected_partition_recovery") is not True:
            raise RuntimeError("Fresh protected deployment requires the verified partition-level Home recovery")
        overlap = verified.get("read_only_rejoin_physical_evidence", {})
        for name in ("admitted-return-manifest.txt", "final-manifest.txt", "return-a.log"):
            proof = seal.parent / "process-evidence-interrupted" / name
            if not proof.is_file() or hashlib.sha256(proof.read_bytes()).hexdigest() != overlap.get(name):
                raise RuntimeError("Fresh protected deployment requires the verified read-only return")
    if automatic_common and not re.fullmatch(r"mac-demo-[0-9]{8}-[0-9]{6}", generation):
        raise ValueError("Protected deployment requires a new timestamped Mac Demo generation")
    rotation_qualification = None
    if args.common_wal_rotation_bytes is not None:
        candidate = images.get("common_qualification_candidate")
        if not automatic_common or not candidate:
            raise RuntimeError("WAL rotation needs a complete Common qualification candidate")
        rotation_qualification = runpy.run_path(str(REPO / "scripts/qualify-mac-common-candidate.py"))[
            "require_complete_qualification"](Path(candidate), Path(images["common_fault_result"]))
        if rotation_qualification["common_sha256"] != images["common_sha256"]:
            raise RuntimeError("WAL rotation qualification differs from both new voter images")
        # Validate before stopping any original container; the same qualified
        # Common is installed on both new sides and their witness at birth.
        runpy.run_path(str(REPO / "scripts/roll-mac-demo-voter.py"))["with_wal_rotation"](
            ["-e", "JAVA_TOOL_OPTIONS="], args.common_wal_rotation_bytes,
            rotation_qualification, images["common_sha256"], 8 * 1024 ** 3)
    client_ack_policy = selected_client_ack_policy(images, os.environ.get("MAC_DEMO_CLIENT_ACK_POLICY", "STRICT_QUORUM"))
    recovery_watch_ms = os.environ.get("MAC_DEMO_RECOVERY_WATCH_MS", "200")
    if not re.fullmatch(r"[0-9]{3,4}", recovery_watch_ms) or not 100 <= int(recovery_watch_ms) <= 5000:
        raise RuntimeError("Common recovery watch interval must be 100–5000 milliseconds")
    image_refs = {kind: images[f"{kind}_IMAGE"] for kind in SERVICES}
    image_ids = {kind: read("docker", "image", "inspect", "-f", "{{.Id}}", image)
                 for kind, image in image_refs.items()}
    if automatic_common:
        verified_bootstrap_jars(args.build, images)
    if args.apply:
        verify_trade_snapshot_codec(image_ids["trade"])
    pairs = [(kind, slot) for kind in SERVICES for slot in SLOTS]
    empty = args.empty_reference is not None
    if empty and (not automatic_common or not args.apply or not args.verify_business):
        raise RuntimeError("Empty installation requires protected Common and real business verification")
    if empty and read("docker", "ps", "-aq"):
        raise RuntimeError("Empty installation requires an empty local Docker container inventory")
    if empty:
        reference = args.empty_reference.resolve(strict=True)
        if reference.stat().st_mode & 0o077:
            raise RuntimeError("Empty deployment reference must be private")
        old = json.loads(reference.read_text())
        previous = old["dc-saas-gateway"]["Config"]["Labels"]["com.docker.compose.project"]
        if (not re.fullmatch(r"mac-demo-[0-9]{8}-[0-9]{6}", previous)
                or old["dc-saas-mysql"]["Config"]["Labels"]["com.docker.compose.project"] != previous):
            raise RuntimeError("Invalid previous Demo reference")
        old_core = {(kind, slot): f"{previous}-{kind}-{slot.lower()}-hostready" for kind, slot in pairs}
        expected = ({f"dc-saas-{name}" for name in (*INFRA, *APPS, *SUPPORT_IMAGES)}
                    | set(old_core.values()) | set(WEB_CONTAINERS.values()))
        if set(old) != expected:
            raise RuntimeError("Incomplete or unexpected empty installation reference")
        control_mounts = [mount for mount in old["dc-saas-gateway"]["Mounts"]
                          if mount["Destination"] == "/srv/dc/control"]
        if (len(control_mounts) != 1 or control_mounts[0].get("Type") != "bind"
                or control_mounts[0].get("RW") is not False
                or Path(control_mounts[0]["Source"]).resolve(strict=True)
                       != (LOCAL / previous / "runtime/control").resolve(strict=True)):
            raise RuntimeError("Empty installation requires the reviewed Demo control configuration")
        running_old_core = running_old_witnesses = running_support = old_names = []
    else:
        old, old_core, old_names, running_old_core, running_old_witnesses, running_support = retired_reference(
            pairs, automatic_common)
    if empty:
        web_image = verified_trading_web_image(images.get("trade_web_IMAGE", old[WEB_CONTAINERS["web"]]["Image"]))
    embedded_jars = [("Common", "common", "com.app.common-mac-demo.jar")]
    if "shared_sha256" in images:
        embedded_jars.append(("shared business", "shared", "com.app.dc-mac-demo.jar"))
    checked_images = [(service, image_refs[kind]) for kind, service in SERVICES.items()]
    if "md_IMAGE" in images:
        checked_images.append(("MDSvr", images["md_IMAGE"]))
    if "gateway_IMAGE" in images:
        checked_images.append(("GW", images["gateway_IMAGE"]))
    for service, image in checked_images:
        for title, jar_kind, file_name in embedded_jars:
            expected_sha = images[f"{jar_kind}_sha256"]
            if read("docker", "image", "inspect", "-f",
                    '{{index .Config.Labels "dc.' + jar_kind + '.jar.sha256"}}',
                    image) != expected_sha:
                raise RuntimeError(f"Wrong {title} image identity: {image}")
            checksum = read("docker", "run", "--rm", "--network", "none", "--entrypoint", "sha256sum",
                            image, f"/srv/dc/dc/{service}/lib/{file_name}").split()[0]
            if checksum != expected_sha:
                raise RuntimeError(f"Wrong {title} bytes: {image}")

    out.mkdir()
    if automatic_common:
        shutil.copyfile(args.build / "images.env", out / "common-release.env")
        with (out / "common-release.env").open("a") as release:
            release.write(f"\nclient_ack_policy={client_ack_policy}\n")
    runtime = out / "runtime"
    gateway = old["dc-saas-gateway"]
    previous_generation = gateway["Config"]["Labels"].get("com.docker.compose.project", "")
    control = Path(next(m["Source"] for m in gateway["Mounts"] if m["Destination"] == "/srv/dc/control"))
    shutil.copytree(control, runtime / "control")
    projection_config = runtime / "control/overrides/ProjectionSvr/config/application.properties"
    projection = projection_config.read_text()
    for key in ("projection.binary.enabled", "projection.trade.binary.enabled"):
        if not re.search(rf"^{re.escape(key)}=(?:true|false)$", projection, re.M):
            raise RuntimeError(f"Missing ProjectionSvr setting: {key}")
        projection = re.sub(rf"^{re.escape(key)}=(?:true|false)$", key + "=true", projection, flags=re.M)
    readmodel = "trade.financial.readmodel.enabled"
    if re.search(rf"^{re.escape(readmodel)}=", projection, re.M):
        projection = re.sub(rf"^{re.escape(readmodel)}=.*$", readmodel + "=true", projection, flags=re.M)
    else:
        projection = projection.rstrip("\n") + "\n" + readmodel + "=true\n"
    projection_config.write_text(projection)
    for child in ("data/mysql", "data/clickhouse", "data/zookeeper", "log/clickhouse", "log/zookeeper"):
        (runtime / child).mkdir(parents=True)
    original_env = (args.template / "t549-services.env").read_text()
    maker_setting = "PUBLIC_SIMULATION_FUNDED_MAKERS"
    maker_modes = {
        next((entry.split("=", 1)[1] for entry in old[f"dc-saas-{name}"]["Config"]["Env"]
              if entry.startswith(maker_setting + "=")), "false")
        for name in ("adminsvr", "robotsvr")
    }
    if len(maker_modes) != 1 or not maker_modes <= {"true", "false"}:
        raise RuntimeError("Existing AdminSvr and RobotSvr disagree on funded simulation mode")
    maker_budget_setting = "TRIAL_LIQUIDITY_MARGIN_BUDGET"
    admin_environment = dict(entry.split("=", 1) for entry in old["dc-saas-adminsvr"]["Config"]["Env"])
    maker_settings = {maker_setting: maker_modes.pop()}
    if maker_budget_setting in admin_environment:
        maker_settings[maker_budget_setting] = admin_environment[maker_budget_setting]
    original_env = update_properties(original_env, maker_settings)
    # This single-host simulation has no binlog replication/PITR consumer.
    # Keep its database-managed history bounded in time across fresh installs.
    original_env = update_properties(original_env, {
        "MYSQL_BINLOG_EXPIRE_LOGS_SECONDS": "21600",
        "MYSQL_MAX_BINLOG_SIZE": "134217728",
    })
    # Carry forward the reviewed running quotas when replacing this Demo.
    # Keep credentials and namespace settings sourced from the template.
    for service, key in (("gateway", "GW_CPU_LIMIT"), ("mdsvr", "MDSVR_CPU_LIMIT"),
                         ("apssvr", "APSSVR_CPU_LIMIT"), ("adminsvr", "ADMINSVR_CPU_LIMIT"),
                         ("mysql", "MYSQL_CPU_LIMIT"), ("projectionsvr", "PROJECTIONSVR_CPU_LIMIT")):
        quota = old[f"dc-saas-{service}"]["HostConfig"]["NanoCpus"]
        if quota:
            original_env = update_properties(original_env, {key: str(quota / 1e9)})
    env = out / "demo.env"
    if empty or re.fullmatch(r"mac-demo-[0-9]{8}-[0-9]{6}", previous_generation):
        # Reuse the existing host/tunnel port so Colima can forward it on
        # every boot; a transient SSH alias is not needed after a restart.
        web_port = ("18088" if empty else
                    env_pairs(LOCAL / previous_generation / "demo.env")["WEB_LISTEN_PORT"])
        if not web_port.isdecimal() or not 1 <= int(web_port) <= 65535:
            raise RuntimeError("Invalid retained Trade Web port")
        original_env = update_properties(original_env, {"WEB_LISTEN_PORT": web_port})
    env.write_text(re.sub(r"^(?:DEPLOY_ROOT|COMPOSE_PROJECT_NAME)=.*\n", "", original_env, flags=re.M)
                   + f"\nDEPLOY_ROOT={runtime}\nCOMPOSE_PROJECT_NAME={generation}\n")
    config = env_pairs(env)
    if args.apply:
        reserve_application_ports(config)
    zk_port = config["ZOOKEEPER_PORT"]
    if not zk_port.isdigit():
        raise RuntimeError("Invalid ZooKeeper port")
    config_root = out / "common"
    control_keys = provision_control_identities(out) if automatic_common else {}
    logging_config = {kind: configured_core_logging(read(
        "docker", "run", "--rm", "--network", "none", "--entrypoint", "cat", image_ids[kind],
        f"/srv/dc/dc/{service}/config/log4j.ini"),
        (runtime / "control" / "overrides" / service / "config" / "log4j.ini").read_text(),
        tape_audit=images.get("order_compact_tape_publication") == "true")
        for kind, service in SERVICES.items()}
    for phase in ("birth", "home", "install", "stage", "hostready"):
        for kind, slot in (pairs if phase != "stage" else [(kind, "A") for kind in SERVICES]):
            target = config_root / f"config-{phase}" / kind / slot / "application.properties"
            target.parent.mkdir(parents=True)
            source = bootstrap / f"config-{phase}" / kind / slot / target.name
            content = source.read_text()
            if f"/otc/{PREVIOUS}/{kind}" not in content:
                raise RuntimeError(f"Template is missing the expected signed Common namespace: {source}")
            content = update_properties(content, common_replication_settings(kind, slot, phase, archive_hours))
            if kind == "order" and args.order_idempotency_max_entries is not None:
                content = update_properties(content, {
                    "order.cluster.idempotency.maxTerminalEntries": args.order_idempotency_max_entries,
                })
            if automatic_common:
                content = update_properties(content, {
                    f"{kind}.common.control.zkUser": "t554-" + kind,
                    f"{kind}.common.control.zkPassword": control_keys[kind],
                })
            if phase == "hostready" and kind == "order":
                # Enable the certified Default execution delivery only in
                # this disposable development generation so its real smoke
                # verifies SQL execution history and MD publication.
                for key in ("order.orderOnly.certifiedDefault.enabled", "order.projection.enabled"):
                    content = re.sub(rf"^{re.escape(key)}=.*\n", "", content, flags=re.M)
                    content = content.rstrip("\n") + f"\n{key}=true\n"
            if phase == "hostready" and kind == "order" and images.get("order_client_id_retention") == "true":
                content = update_properties(content, {"order.cluster.idempotency.publishExpiry": "true"})
            if phase == "hostready" and automatic_common:
                prefix = f"{kind}.common.nodeRuntime."
                content = update_properties(content, {prefix + key: value for key, value in {
                    "automaticRecovery": "true", "witnessRoot": HA_WITNESS,
                    "signedSourceHmacDir": HA_SOURCE_AUTH, "peerDataRoot": HA_PEER,
                    "recoveryWatchMs": recovery_watch_ms,
                    "snapshotSweepMs": "300000",
                    "originalHomeLedgerDir": f"{VOLUMES['born']}/{SERVICES[kind]}/original-home",
                }.items()})
            target.write_text(content.replace(PREVIOUS, generation))
            target.with_name("log4j.ini").write_text(logging_config[kind])
    rotations = rotate_recovery_rsa_keys(out)
    signer_root = new_demo_signers(out)
    (out / "recovery-rsa-rotation.json").write_text(json.dumps(rotations, indent=2) + "\n")
    witness_roots = {kind: configure_common_witness(config_root, kind, namespace, zk_port, control_keys[kind + "-reader"])
                     for kind in SERVICES} if automatic_common else {}
    witness_pins = {}
    for kind, root in witness_roots.items():
        public = signer_root / "public"
        names = re.findall(r"^voter\.[ab]\.publicKey=/public/([A-Za-z0-9_.-]+)$",
                           (root / "witness.properties").read_text(), re.M)
        if len(names) != 2 or len(set(names)) != 2 or any(not (public / key).is_file() for key in names) or (
                (public / names[0]).read_bytes() == (public / names[1]).read_bytes()):
            raise RuntimeError(f"{SERVICES[kind]} needs two distinct new physical identities")
        witness_pins[kind] = public
    for file in (runtime / "control").rglob("*"):
        if file.is_file() and file.suffix in {".ini", ".xml", ".properties"}:
            data = file.read_bytes()
            updated = data.replace(f"/otc/{PREVIOUS}".encode(), namespace.encode())
            if re.fullmatch(r"mac-demo-[0-9]{8}-[0-9]{6}", previous_generation):
                updated = updated.replace(f"/otc/{previous_generation}".encode(), namespace.encode())
            if file.name == "log4j.ini":
                updated = bounded_application_logging(updated.decode()).encode()
            if updated != data:
                file.write_bytes(updated)

    tools = config_root / "tools"
    tools.mkdir()
    shutil.copytree(bootstrap / "manifests", tools / "manifests")
    sources = []
    installer = "T554ProtectedNamespaceInstaller" if automatic_common else "T530VirginZkManifestInstaller"
    for name in (installer + ".java", "T530OriginalE1DualPhysicalGenesisSeal.java"):
        source = tools / name
        template = (REPO / "scripts/java" if name == "T554ProtectedNamespaceInstaller.java" else bootstrap / "tools") / name
        source.write_text(template.read_text().replace(PREVIOUS, generation))
        sources.append(str(source))
    java_home = Path(read("/usr/libexec/java_home", "-v", "1.8"))
    image_libraries = args.build / "order/image/lib"
    maven_dependencies = args.build / "order/target/dependency"
    dependency_root = maven_dependencies if maven_dependencies.is_dir() else image_libraries
    project_libraries = (verified_bootstrap_jars(args.build, images) if automatic_common else
                         sorted(path for path in image_libraries.glob("*.jar")
                                if path.name.startswith(("com.app.common-", "com.app.dc-"))))
    third_party_libraries = sorted(path for path in dependency_root.glob("*.jar")
                                   if not path.name.startswith(("com.app.common-", "com.app.dc-")))
    classpath = os.pathsep.join(str(path) for path in (*project_libraries, *third_party_libraries))
    run(str(java_home / "bin/javac"), "-cp", classpath,
        "-d", str(tools), *sources)

    # Pin ancillary services to the precise images that serve this Mac today.
    # Compose supplies all normal container wiring. The retired project is
    # preserved under its existing labels and never selected by this project.
    override = out / "compose.images.json"
    pinned = {}
    for name in (*INFRA, *APPS):
        reference = f"local/{generation}-{name}:retained"
        image = old[f"dc-saas-{name}"]["Image"]
        if name == "mdsvr" and "md_IMAGE" in images:
            image = images["md_IMAGE"]
            reference = f"local/{generation}-{name}:built"
        if name == "gateway" and "gateway_IMAGE" in images:
            image = images["gateway_IMAGE"]
            reference = f"local/{generation}-{name}:built"
        run("docker", "image", "tag", image, reference)
        pinned[name] = {"image": reference}
        if name == "apssvr":
            previous_options = dict(entry.split("=", 1) for entry in
                                    old["dc-saas-apssvr"]["Config"]["Env"])
            network_options = {key: previous_options[key] for key in
                               ("JAVA_TOOL_OPTIONS", "EXTRA_JAVA_OPTS")
                               if previous_options.get(key)}
            if network_options:
                pinned[name]["environment"] = network_options
    for name, (setting, default) in SUPPORT_IMAGES.items():
        reference = f"local/{generation}-{name}:retained"
        image = images.get(setting) if name == PROJECTION else None
        if image is not None:
            projection_sha = images.get("projection_history_sha256")
            if (not projection_sha or not re.fullmatch(r"[0-9a-f]{64}", projection_sha)
                    or read("docker", "image", "inspect", "-f",
                            '{{index .Config.Labels "dc.demo.projection.history.sha256"}}', image) != projection_sha):
                raise RuntimeError("Projection image identity differs from the certified build")
            projection_check = read("docker", "run", "--rm", "--network", "none", "--entrypoint", "sh",
                                    image, "-ec", "cd /srv/dc/dc/ProjectionSvr/classes && "
                                    "sha256sum -c ../t554-compiled.sha256 >/dev/null && "
                                    "sha256sum ../t554-compiled.sha256").split()[0]
            if projection_check != projection_sha:
                raise RuntimeError("Projection class bytes differ from the certified build")
        else:
            previous = old.get(f"dc-saas-{name}")
            original = previous["Image"] if previous else default
            if name == "robotsvr":
                image = verified_robot_image(images, original, maker_settings[maker_setting] == "true",
                                             os.environ.get(setting))
            else:
                image = os.environ.get(setting, original)
        run("docker", "image", "tag", read("docker", "image", "inspect", "-f", "{{.Id}}", image), reference)
        pinned[name] = {"image": reference}
    if empty:
        for service, name in WEB_CONTAINERS.items():
            pinned[service] = {"image": web_image if service == "web" else old[name]["Image"], "container_name": name}
    override.write_text(json.dumps({"services": pinned}))
    compose = ("docker", "compose", "-p", generation, "--env-file", str(env),
               "-f", str(REPO / "compose.yaml"), "-f", str(override))
    run(*compose, "config", "--quiet")
    old_manifest = out / "retired-containers.json"
    rollback_names = {name: f"{generation}-retired-{name}" for name in old_names}
    old_manifest.write_text(json.dumps({name: {"id": old[name]["Id"], "retired": rollback_names[name],
                                               "running": old[name]["State"]["Running"],
                                               "restart_policy": old[name]["HostConfig"]["RestartPolicy"]}
                                       for name in old_names}, indent=2))
    report(f"Prepared {generation}, Common {images['common_sha256'][:12]}, client confirmation {client_ack_policy}")
    if not args.apply:
        report("Prepared configuration only. Supply --apply with a new run directory to replace the Mac Demo.")
        return

    def docker_name(phase, kind, slot):
        return f"{generation}-{kind}-{slot.lower()}-{phase}"

    def start(phase, kind, slot):
        old_node = old[old_core[kind, slot]]
        service = SERVICES[kind]
        name = docker_name(phase, kind, slot)
        config_file = config_root / f"config-{phase}" / kind / slot / "application.properties"
        restart_policy = "on-failure" if phase == "hostready" and automatic_common else "no"
        flags = ["--name", name, "--network", "host", "--restart", restart_policy, *DOCKER_LOG_OPTIONS, "--label",
                 f"otc.mac.demo.generation={generation}"]
        environment = old_node["Config"]["Env"]
        memory = old_node["HostConfig"]["Memory"]
        if phase == "hostready" and memory_settings[kind]:
            heap, container = memory_settings[kind]
            options = next(entry for entry in environment if entry.startswith("JAVA_OPTS="))
            updated, count = re.subn(r"(?<!\S)-Xmx\d+[kKmMgG]?(?=\s|$)", f"-Xmx{heap}m", options)
            if count != 1:
                raise RuntimeError(f"Expected one explicit {service} Java heap size")
            environment = [updated if entry == options else entry for entry in environment]
            memory = container * 1024**2
        for value, flag in ((memory, "--memory"), (old_node["HostConfig"]["NanoCpus"], "--cpus")):
            if value:
                flags.extend([flag, str(value if flag == "--memory" else value / 1e9)])
        phase_policy = client_ack_policy if phase == "hostready" and automatic_common else "STRICT_QUORUM"
        for entry in low_pause_gc_environment(gc_observation_environment(
                client_ack_environment(environment, phase_policy))):
            flags.extend(["-e", entry])
        if phase == "hostready" and rotation_qualification is not None:
            flags = runpy.run_path(str(REPO / "scripts/roll-mac-demo-voter.py"))["with_wal_rotation"](
                flags, args.common_wal_rotation_bytes, rotation_qualification,
                images["common_sha256"], 8 * 1024 ** 3)
        if automatic_common:
            flags.extend(["-e", f"OTC_PROTECTED_CONTROL_NAMESPACE={namespace}/{kind}"])
        flags.extend(["--label", f"otc.common.client_ack_policy={phase_policy}"])
        flags.extend(voter_runtime_mounts[kind, slot])
        for entry in (slot.lower(), "public"):
            flags.extend(["-v", f"{signer_root / entry}:/read-only-original-rsa/{entry}:ro"])
        if phase == "hostready" and automatic_common:
            volume = f"{generation}-ready"
            peer = "B" if slot == "A" else "A"
            local = f"{service}/{service}{slot}"
            flags.extend(owned_mount(volume, local, f"{VOLUMES['ready']}/{local}"))
            flags.extend(owned_mount(volume, f"{service}/{service}{peer}", HA_PEER, read_only=True))
            root = witness_roots[kind]
            flags.extend(["-v", f"{generation}-born:{VOLUMES['born']}:ro", "-v",
                          f"{root}/public/witness.pub.der:{HA_WITNESS}/witness.pub.der:ro", "-v",
                          f"{generation}-{kind}-witness:{HA_WITNESS}/receipts:ro", "-v",
                          f"{root}/source-auth:{HA_SOURCE_AUTH}:ro"])
        else:
            for key, dest in VOLUMES.items():
                flags.extend(["-v", f"{generation}-{key}:{dest}"])
        flags.extend(["-v", f"{runtime}/control:/srv/dc/control:ro", "-v",
                      f"{config_file}:/srv/dc/dc/{service}/config/application.properties:ro", "-v",
                      f"{config_file.with_name('log4j.ini')}:/srv/dc/dc/{service}/config/log4j.ini:ro"])
        if phase == "hostready" and automatic_common:
            (config_file.parent / "voter-launch.json").write_text(json.dumps({"flags": flags, "image": image_ids[kind]}))
        run("docker", "run", "-d", *flags, image_ids[kind], capture=True)
        return name

    def start_witness(kind):
        service, root = SERVICES[kind], witness_roots[kind]
        name = f"{generation}-{kind}-witness"
        flags = ["--name", name, "--network", "host", "--restart", "unless-stopped", *DOCKER_LOG_OPTIONS,
                 "--memory", "512m", "--label",
                 f"otc.mac.demo.generation={generation}", "-v", f"{generation}-born:{VOLUMES['born']}:ro",
                 "-v", f"{runtime}/control:/control:ro", "-v", f"{witness_pins[kind]}:/public:ro", "-v",
                 f"{root}/identity:{HA_WITNESS_SETTINGS}/identity:ro", "-v",
                 f"{root}/witness.properties:{HA_WITNESS_SETTINGS}/witness.properties:ro", "-v",
                 f"{root}/public/witness.pub.der:{HA_WITNESS}/witness.pub.der:ro", "-v",
                 f"{generation}-{kind}-witness:{HA_WITNESS}/receipts"]
        for slot in SLOTS:
            flags.extend(owned_mount(f"{generation}-ready", f"{service}/{service}{slot}",
                                     f"/srv/dc/data/t554-voter-{slot.lower()}", read_only=True))
        run("docker", "run", "-d", *flags, "--entrypoint", "java", image_ids[kind], "-Xms32m", "-Xmx384m",
            "-Djava.security.auth.login.config=/control/jaas.ini", "-cp", f"/srv/dc/dc/{service}/lib/*",
            "com.app.common.replication.CommonCertifiedFirstReadyE2WitnessProcess",
            f"{HA_WITNESS_SETTINGS}/witness.properties", capture=True)
        return name

    def start_phase(phase, selected=pairs):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            return list(executor.map(lambda item: start(phase, *item), selected))

    def logs(name):
        result = subprocess.run(["docker", "logs", name], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, check=True)
        return result.stdout

    def wait_log(nodes, marker, timeout=180):
        def logged():
            complete = True
            for node in nodes:
                if marker in logs(node):
                    continue
                status = read("docker", "inspect", "-f", "{{.State.Status}}", node)
                if status == "exited":
                    raise RuntimeError(f"{node} exited before {marker}. See docker logs {node}")
                complete = False
            return complete
        until(logged, f"{marker} in {nodes}", timeout)

    def leases_released(selected):
        for kind in {kind for kind, _ in selected}:
            result = read("docker", "exec", "dc-saas-zookeeper", "zkCli.sh",
                          "-server", f"127.0.0.1:{zk_port}", "ls", f"{namespace}/{kind}/leases")
            matches = [line.strip() for line in result.splitlines()
                       if re.fullmatch(r"\[[A-Za-z0-9_, .-]*\]", line.strip())]
            if not matches or any(SERVICES[kind] + slot in matches[-1]
                                  for group, slot in selected if group == kind):
                return False
        return True

    def wait_lease_release(selected):
        until(lambda: leases_released(selected), f"ZooKeeper leases released for {selected}", 75)

    def stop(nodes):
        if nodes:
            run("docker", "stop", "--time", "8", *nodes, capture=True)

    def sql(text):
        run("docker", "exec", "-i", "dc-saas-mysql", "sh", "-c",
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql --protocol=TCP '
            '-h127.0.0.1 -P"$MYSQL_TCP_PORT" -uroot dc', input=text, capture=True)

    def rollback():
        new_nodes = read("docker", "ps", "-aq", "--filter", f"label=otc.mac.demo.generation={generation}").splitlines()
        new_services = read("docker", "ps", "-aq", "--filter",
                            f"label=com.docker.compose.project={generation}").splitlines()
        failed_containers = sorted(set(new_nodes + new_services))
        if failed_containers:
            run("docker", "update", "--restart", "no", *failed_containers, capture=True)
        stop(new_nodes)
        stop(new_services)
        if empty:
            report("Failed empty deployment stopped. New containers and evidence retained for diagnosis.")
            return
        held = {}
        for identifier in new_services:
            name = read("docker", "inspect", "-f", "{{.Name}}", identifier).lstrip("/")
            if not re.fullmatch(r"dc-saas-[a-z0-9-]+", name):
                raise RuntimeError(f"Unexpected service in the failed Mac Demo: {name}")
            retained_name = f"{generation}-held-{name}"
            run("docker", "rename", identifier, retained_name, capture=True)
            held[name] = {"id": identifier, "held": retained_name}
        if held:
            (out / "held-failed-generation.json").write_text(json.dumps(held, indent=2, sort_keys=True) + "\n")
        for name in old_names:
            identifier = old[name]["Id"]
            if read("docker", "inspect", "-f", "{{.Name}}", identifier) != "/" + name:
                run("docker", "rename", identifier, name)
        for container in old.values():
            restore_container_restart_policy(container)
        for group in (INFRA, APPS):
            run("docker", "start", *(f"dc-saas-{x}" for x in group), capture=True)
        if running_old_witnesses:
            run("docker", "start", *running_old_witnesses, capture=True)
        if running_old_core:
            run("docker", "start", *running_old_core, capture=True)
        if running_support:
            run("docker", "start", *running_support, capture=True)

    def tool(class_name, *arguments, native_volume=False, provision=False):
        public = signer_root / "public"
        flags = ["--network", "host", "-v", f"{tools}:/tools:ro", "-v",
                 f"{runtime}/control:/control:ro", "-v", f"{public}:/public:ro"]
        if native_volume:
            flags.extend(["-v", f"{generation}-born:{VOLUMES['born']}"])
        if provision:
            flags.extend(["-v", f"{out}/install-control.properties:/run/t554-install.properties:ro"])
        return run("docker", "run", "--rm", *flags, "--entrypoint", "java", image_refs["order"],
            "-Djava.security.auth.login.config=/control/jaas.ini", "-cp",
            "/tools:/srv/dc/dc/OrderSvr/lib/*", class_name, *arguments, capture=provision)

    try:
        if not empty:
            report("Taking the old Mac Demo offline. Its containers and data remain available for rollback.")
            run("docker", "update", "--restart", "no", *(old[name]["Id"] for name in old_names), capture=True)
            stop(running_old_witnesses)
            stop([*running_old_core, *(f"dc-saas-{x}" for x in APPS)])
            stop(running_support)
            stop([f"dc-saas-{x}" for x in INFRA])
            for name, retired in rollback_names.items():
                run("docker", "rename", old[name]["Id"], retired)
        require_common_replication_ports("birth")
        run(*compose, "up", "-d", "--pull", "never", "--wait", "--wait-timeout", "360", *INFRA)
        if read("docker", "inspect", "-f", '{{index .Config.Labels "com.docker.compose.project"}}',
                "dc-saas-mysql") != generation:
            raise RuntimeError("Refusing to initialize a MySQL container outside the new generation")
        report("Fresh MySQL, ClickHouse and ZooKeeper are healthy")
        for migration in sorted((REPO / "mysql/migrations").glob("*.sql")):
            report(f"Applying {migration.name}")
            try:
                sql(migration.read_text())
            except subprocess.CalledProcessError as failure:
                code = re.search(r"ERROR [0-9]+ \([A-Z0-9]+\) at line [0-9]+", failure.stderr or "")
                detail = code.group(0) if code else "MySQL rejected migration"
                raise RuntimeError(f"{migration.name}: {detail}") from failure
        admin = shlex.split(config["PLATFORM_ADMIN_USERNAME"])[0]
        password = shlex.split(config["PLATFORM_ADMIN_PASSWORD"])[0]
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{3,64}", admin) or not password or password == "replace-with-generated-secret":
            raise RuntimeError("Missing protected platform administrator credentials")
        digest = hashlib.sha256(password.encode()).hexdigest()
        sql("INSERT INTO dc_users(user_id,user_name,name,password,user_type,enable,remark,create_time,"
            "update_time,enable_trade,enable_cash_in,enable_cash_out,close_by,location) "
            f"VALUES('{admin}','{admin}','Platform Administrator','{digest}','1','1','Mac Demo',"
            "NOW(3),NOW(3),'0','0','0','mac-demo','PLATFORM') "
            "ON DUPLICATE KEY UPDATE password=VALUES(password),enable='1',update_time=NOW(3);")
        run(sys.executable, str(REPO / "scripts/provision-robot-service-user.py"),
            "--env-file", str(env), "--mysql-container", "dc-saas-mysql")
        # Login can initialize while the physical voters are being installed.
        # It needs the migrated SQL schema and the Robot identity above.
        run(*compose, "up", "-d", "--pull", "never", "--no-deps", "loginsvr")
        volume_keys = [*VOLUMES, *(f"{kind}-witness" for kind in witness_roots)]
        for key in volume_keys:
            run("docker", "volume", "create", "--label", f"otc.mac.demo.generation={generation}",
                f"{generation}-{key}", capture=True)
        voter_runtime_mounts = {(kind, slot): prepare_voter_runtime_storage(generation, kind, slot, image_ids[kind])
                                for kind, slot in pairs}
        manifests = [f"/tools/manifests/{kind}-e1-recovering.manifest" for kind in SERVICES]
        if automatic_common:
            installed = tool(installer, f"127.0.0.1:{zk_port}", namespace, "/run/t554-install.properties",
                             *manifests, provision=True)
            origins = bind_witness_origins(installed.stdout, witness_roots)
            (out / "protected-control-installation.json").write_text(json.dumps({
                "namespace": namespace, "common_sha256": images["common_sha256"],
                "installer_sha256": hashlib.sha256((tools / (installer + ".class")).read_bytes()).hexdigest(),
                "manifest_creation_zxid": origins,
                "verified_denied_writers": ["anonymous", "read_only_witness", "other_service"],
                "initial_manifest_sha256": {kind: hashlib.sha256(
                    (tools / "manifests" / f"{kind}-e1-recovering.manifest").read_bytes()).hexdigest()
                    for kind in SERVICES},
            }, indent=2, sort_keys=True) + "\n")
        else:
            tool(installer, f"127.0.0.1:{zk_port}", *manifests)
        birth = start_phase("birth")
        wait_log(birth, "COMMON_FIRST_BOOT_ONLY_LOCAL_RSA_E1_VOTER_FLEET_FSYNC_PASS")
        until(lambda: all(read("docker", "inspect", "-f",
                              "{{.State.Status}}:{{.State.ExitCode}}", node) == "exited:0"
                          for node in birth), "four successful birth processes", 75)
        wait_lease_release(pairs)
        tool("com.app.common.replication.T530OriginalE1DualPhysicalGenesisSeal",
             VOLUMES["born"], "/public", native_volume=True)
        run("docker", "run", "--rm", "--network", "none", "--entrypoint", "mkdir",
            "-v", f"{generation}-born:{VOLUMES['born']}", image_refs["order"], "-p",
            *(f"{VOLUMES['born']}/{service}/original-home" for service in SERVICES.values()),
            *(f"{VOLUMES['born']}/{SERVICES[kind]}/{SERVICES[kind]}{slot}/transactions/P{i:03d}"
              for kind, slot in pairs for i in range(256)), capture=True)
        install = start_phase("install")
        def durable_install():
            for kind, slot in pairs:
                service = SERVICES[kind]
                result = subprocess.run(["docker", "exec", docker_name("install", kind, slot), "sh", "-c",
                                         f"find {VOLUMES['born']}/{service}/{service}{slot}/transactions"
                                         " -name '*.recovery' -exec grep -l '^phase=REPLAY_COMPLETE$' {} + | wc -l"],
                                        capture_output=True, text=True)
                if result.returncode or result.stdout.strip() != "256":
                    name = docker_name("install", kind, slot)
                    if read("docker", "inspect", "-f", "{{.State.Status}}", name) == "exited":
                        raise RuntimeError(f"{name} exited before its durable business install. See docker logs {name}")
                    return False
            return True
        until(durable_install, "256 persisted recovery ledgers on each physical voter", 480)
        stop(install)
        wait_lease_release(pairs)
        home = start_phase("home")
        wait_log(home, "COMMON_ORIGINAL_HOME_E1_PHYSICAL_RSA_FSYNC_PASS")
        stop([docker_name("home", kind, "A") for kind in SERVICES])
        wait_lease_release([(kind, "A") for kind in SERVICES])
        stage = start_phase("stage", [("order", "A"), ("trade", "A")])
        wait_log(stage, "COMMON_ORIGINAL_FIRST_E2_READY_CAS_PASS", 240)
        stop([*stage, *(docker_name("home", kind, "B") for kind in SERVICES)])
        wait_lease_release(pairs)
        report("Both Common clusters published their signed first READY generation")
        run("docker", "run", "--rm", "--network", "none", "--entrypoint", "mkdir",
            "-v", f"{generation}-ready:{VOLUMES['ready']}", image_refs["order"], "-p",
            *(f"{VOLUMES['ready']}/{SERVICES[kind]}/{SERVICES[kind]}{slot}/snapshots"
              for kind, slot in pairs), capture=True)
        run(*compose, "up", "-d", "--pull", "never", "--no-deps",
            *(app for app in APPS if app != "loginsvr"), PROJECTION)
        if automatic_common:
            for kind, service in SERVICES.items():
                witness_name = start_witness(kind)
                wait_log([witness_name], "COMMON_FIRST_READY_E2_WITNESS_STARTED service=" + service, 180)
                if read("docker", "exec", witness_name, "sha256sum",
                        f"/srv/dc/dc/{service}/lib/com.app.common-mac-demo.jar").split()[0] != images["common_sha256"]:
                    raise RuntimeError(f"{service}: witness Common bytes differ from the verified build")
        require_common_replication_ports("hostready")
        ready = start_phase("hostready")
        for name, (kind, slot) in zip(ready, pairs):
            wait_log([name], f"Started {SERVICES[kind]}", 240)
            service = SERVICES[kind]
            wait_log([name], f"COMMON_GATEWAY_DISCOVERY_CERTIFIED service={service} node={service}{slot}", 180)
            count = read("docker", "exec", name, "sh", "-c", 'find "$1" -name business.wal | wc -l',
                         "--", f"{VOLUMES['ready']}/{service}/{service}{slot}/{service}/{service}{slot}")
            if count != "256":
                raise RuntimeError(f"{name}: expected 256 opened physical WALs, found {count}")
            for title, jar_kind, file_name in embedded_jars:
                running_sha = read("docker", "exec", name, "sha256sum",
                                   f"/srv/dc/dc/{service}/lib/{file_name}").split()[0]
                if running_sha != images[f"{jar_kind}_sha256"]:
                    raise RuntimeError(f"{name}: runtime {title} bytes differ from the build")
            if automatic_common:
                threads = read("docker", "exec", name, "jstack", "1")
                if ('"common-witnessed-return"' not in threads
                        or not re.search(r'^"common-failover-cold-\d+"', threads, re.M)):
                    raise RuntimeError(f"{name}: Common automatic recovery threads are not running")
        for kind, service in SERVICES.items():
            manifest = read("docker", "exec", "dc-saas-zookeeper", "zkCli.sh", "-server",
                            f"127.0.0.1:{zk_port}", "get", f"{namespace}/{kind}/manifest")
            expected = {f"P{i:03d}|2|{service}{'A' if i < 128 else 'B'}|"
                        f"{service}{'B' if i < 128 else 'A'}|STRICT_QUORUM|READY" for i in range(256)}
            actual = {line for line in manifest.splitlines() if re.match(r"^P[0-9]{3}\|", line)}
            if actual != expected:
                raise RuntimeError(f"{service}: unexpected live E2 manifest")
        wait_log(["dc-saas-projectionsvr"], "Started ProjectionSvr", 180)
        wait_log(["dc-saas-projectionsvr"], "CERTIFIED_TRADE_FINANCIAL_READMODEL_STARTED", 180)
        wait_log(["dc-saas-projectionsvr"], "Projection binary consumer started", 180)
        wait_log(["dc-saas-projectionsvr"], "Trade projection binary consumer started", 180)
        wait_log(["dc-saas-loginsvr"], "ZK_CLUSTER_STATUS_LOG_STARTED service:LoginSvr", 240)
        run(*compose, "up", "-d", "--pull", "never", "--no-deps", "robotsvr", "liqsvr")
        report("Four new JVMs and ProjectionSvr started. Business verification can run on this generation.")
        if args.verify_business:
            started = time.monotonic()
            run("bash", str(REPO / "scripts/verify-mac-demo-fresh.sh"), str(out))
            report(f"Business verification passed in {int(time.monotonic() - started)}s")
        if empty:
            run(*compose, "up", "-d", "--pull", "never", "--no-deps", "--wait",
                "--wait-timeout", "180", *WEB_CONTAINERS)
        sync_trade_web_gateway(generation, config)
    except (Exception, KeyboardInterrupt):
        report(f"Fresh startup or baseline verification failed. Rolling back with {old_manifest}")
        try:
            rollback()
            if not empty:
                report("Restored the original containers and their recorded running state")
        except (RuntimeError, subprocess.CalledProcessError):
            report(f"Rollback needs attention. Container IDs and names are recorded in {old_manifest}")
        raise


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"{' '.join(map(str, exc.cmd[:2]))} failed with exit {exc.returncode}")
    except RuntimeError as exc:
        sys.exit(str(exc))

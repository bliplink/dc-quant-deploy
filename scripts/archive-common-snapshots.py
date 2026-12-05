#!/usr/bin/env python3
"""Compress superseded Common v2 primary snapshots in place for cold storage.

Common only serves the current pin from this directory. Keep the pinned image,
the previous two images, and all recent images available as original files.
The .properties seal stays at its original path. To recover an archived image
offline, decompress its .snapshot.gz and check the SHA-256 in that seal.
"""

import argparse
import base64
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time


IMAGE = re.compile(r"e([1-9][0-9]*)-s([1-9][0-9]*)-([a-f0-9]{64})\.snapshot")
ARCHIVE = re.compile(IMAGE.pattern + r"\.gz")
PARTITION = re.compile(r"P[0-9]{3}")
PIN = re.compile(rb"opaque-v2\n([1-9][0-9]*)\n([1-9][0-9]*)\n([a-f0-9]{64})\n")
CHUNK = 1 << 20
SERVICES = {"order": "OrderSvr", "trade": "TradeSvr"}


def open_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f"expected regular file: {path}")
    return os.fdopen(fd, "rb")


def read_small(path, limit):
    with open_regular(path) as source:
        data = source.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError(f"invalid metadata size: {path}")
    return data


def read_pin(directory, verify=False):
    match = PIN.fullmatch(read_small(directory / "opaque-v2-current.pin", 256))
    if not match:
        raise ValueError(f"invalid Common snapshot pin: {directory}")
    epoch, sequence, digest = match.groups()
    image = directory / f"e{epoch.decode()}-s{sequence.decode()}-{digest.decode()}.snapshot"
    verify_seal(image, int(epoch), int(sequence), digest.decode())
    with open_regular(image) as source:
        if verify:
            actual = hashlib.sha256()
            while block := source.read(CHUNK):
                actual.update(block)
            if actual.hexdigest().encode() != digest:
                raise ValueError(f"pinned Common snapshot hash mismatch: {image}")
    return int(epoch), int(sequence)


def verify_seal(image, epoch, sequence, digest):
    data = read_small(image.with_suffix(".properties"), 8192)
    entries = {}
    for line in data.decode("ascii").splitlines():
        if not line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        if key in entries:
            raise ValueError(f"duplicate Common seal field: {image}")
        entries[key] = value
    expected = {
        "format": "2", "partition": image.parent.name, "epoch": str(epoch),
        "sequence": str(sequence), "committedStateSeq": str(sequence),
        "committedStateEpoch": str(epoch), "commitMarkerSeq": "0", "sha256": digest,
    }
    if entries != expected:
        raise ValueError(f"Common seal does not match archived snapshot: {image}")
    return data


def verify_archive(path, length, digest):
    actual = hashlib.sha256()
    size = 0
    with open_regular(path) as archived, gzip.GzipFile(fileobj=archived) as restored:
        while block := restored.read(CHUNK):
            size += len(block)
            if size > length:
                raise ValueError(f"archive exceeds original size: {path}")
            actual.update(block)
    if size != length or actual.hexdigest() != digest:
        raise ValueError(f"archive does not match original seal: {path}")


def identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def archive_image(image, epoch, sequence, digest, include_retired):
    seal = verify_seal(image, epoch, sequence, digest)
    destination = image.with_suffix(".snapshot.gz")
    directory_fd = os.open(image.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with open_regular(image) as source:
            info = os.fstat(source.fileno())
            if info.st_nlink != 1:
                return 0
            fd, temporary = tempfile.mkstemp(prefix=".otc-archive-", dir=image.parent)
            try:
                source_hash = hashlib.sha256()
                with os.fdopen(fd, "wb") as output:
                    with gzip.GzipFile(filename="", fileobj=output, mode="wb",
                                       compresslevel=1, mtime=0) as compressed:
                        while block := source.read(CHUNK):
                            source_hash.update(block)
                            compressed.write(block)
                    output.flush()
                    os.fsync(output.fileno())
                if source_hash.hexdigest() != digest:
                    raise ValueError(f"source does not match original seal: {image}")
                verify_archive(temporary, info.st_size, digest)
                if os.stat(temporary).st_blocks >= info.st_blocks:
                    return 0
                try:
                    os.link(temporary, destination, follow_symlinks=False)
                except FileExistsError:
                    verify_archive(destination, info.st_size, digest)
                os.fsync(directory_fd)
            finally:
                os.unlink(temporary)
            # Recheck the pin after compression, before releasing the source.
            pin = read_pin(image.parent)
            if not superseded(epoch, sequence, pin, include_retired):
                return 0
            if (identity(image.lstat()) != identity(info)
                    or verify_seal(image, epoch, sequence, digest) != seal):
                raise ValueError(f"sealed source changed during archiving: {image}")
            saved = (info.st_blocks - destination.stat().st_blocks) * 512
            image.unlink()
            os.fsync(directory_fd)
            return saved
    finally:
        os.close(directory_fd)


def superseded(epoch, sequence, pin, include_retired):
    return (epoch, sequence) < pin and (epoch == pin[0] or include_retired)


def candidates(directory, cutoff, apply, include_retired):
    pin = read_pin(directory, verify=apply)
    images = []
    sequences = set()
    for image in directory.iterdir():
        if apply and re.fullmatch(r"\.otc-archive-[a-z0-9_]{8}", image.name):
            # The volume-wide lock excludes other archivers. Only our own
            # unpublished temporary files can remain after a crash.
            if stat.S_ISREG(image.lstat().st_mode):
                image.unlink()
        match = IMAGE.fullmatch(image.name)
        if match:
            key = int(match[1]), int(match[2])
            if not superseded(*key, pin, include_retired):
                continue
            if key in sequences:
                raise ValueError(f"ambiguous Common snapshot coordinate: {directory} {key}")
            sequences.add(key)
            images.append((key, image, match[3]))
    # Retain two previous plaintext snapshots even on low-traffic shards.
    images.sort(reverse=True)
    for (epoch, sequence), image, digest in reversed(images[2:]):
        info = image.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
            yield image, epoch, sequence, digest, info.st_size


def expire_archives(directory, cutoff, apply):
    """The primary recovery catalog selects plaintext. Expire only the
    superseded cold copy and leave its seal and every raw image in place."""
    expired = 0
    released = 0
    pin = None
    for archived in directory.iterdir():
        match = ARCHIVE.fullmatch(archived.name)
        if not match:
            continue
        info = archived.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mtime > cutoff:
            continue
        image = archived.with_suffix("")
        if os.path.lexists(image):
            continue
        if pin is None:
            pin = read_pin(directory, verify=apply)
        epoch, sequence = int(match[1]), int(match[2])
        if not superseded(epoch, sequence, pin, include_retired=True):
            continue
        verify_seal(image, epoch, sequence, match[3])
        if apply:
            if (identity(archived.lstat()) != identity(info) or os.path.lexists(image)
                    or not superseded(epoch, sequence, read_pin(directory), include_retired=True)):
                continue
            archived.unlink()
        expired += 1
        released += info.st_blocks * 512
    if apply and expired:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return expired, released


def primary_partitions(root, services):
    for name in services:
        service = SERVICES[name]
        for suffix in ("A", "B"):
            snapshots = root / service / (service + suffix) / "snapshots"
            if not snapshots.is_dir():
                continue
            if snapshots.resolve() != snapshots:
                raise ValueError(f"unsafe Common snapshot path: {snapshots}")
            for directory in sorted(snapshots.iterdir()):
                if not PARTITION.fullmatch(directory.name):
                    continue
                if directory.resolve() != directory or not directory.is_dir():
                    raise ValueError(f"unsafe Common partition path: {directory}")
                if not (directory / "opaque-v2-current.pin").exists():
                    continue
                yield directory


def expire_snapshots(root, cutoff, apply, services):
    expired = released_bytes = 0
    if cutoff is not None:
        for directory in primary_partitions(root, services):
            try:
                count, size = expire_archives(directory, cutoff, apply)
            except (OSError, ValueError) as error:
                print(f"Could not complete expiry in {directory}: {error}", file=sys.stderr)
                continue
            expired += count
            released_bytes += size
    return expired, released_bytes


def archive(root, apply, limit, cutoff, include_retired, ready=None, services=SERVICES):
    count = source_bytes = saved = 0
    report_at = 4 << 30
    for directory in primary_partitions(root, services):
        if ready is not None and not ready(directory.name):
            continue
        for image, epoch, sequence, digest, size in candidates(directory, cutoff, apply, include_retired):
            if limit and source_bytes + size > limit:
                return count, source_bytes, saved
            if ready is not None and not ready(directory.name):
                print(f"Paused archive for {directory.name} after its voter readiness changed")
                break
            source_bytes += size
            if apply:
                released = archive_image(image, epoch, sequence, digest, include_retired)
                if released == 0:
                    continue
                saved += released
            count += 1
            if apply and source_bytes >= report_at:
                print(f"images={count} source_bytes={source_bytes} saved_bytes={saved}", flush=True)
                report_at = source_bytes + (4 << 30)
    return count, source_bytes, saved


def ready_partitions(address, namespace, service):
    if not re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", address):
        raise ValueError("expected the original local ZooKeeper address")
    if not re.fullmatch(r"/otc/[A-Za-z0-9_.-]+", namespace):
        raise ValueError("expected the original Common namespace")
    partitions = {f"P{number:03d}" for number in range(256)}
    cli = ["dc-saas-zookeeper", "zkCli.sh", "-server", address]
    phase = "manifest"

    def unavailable(reason):
        # Diagnose a deferred batch without exporting ZooKeeper payloads,
        # session tokens or exception text. Failure still grants no work.
        print(json.dumps({"event": "ARCHIVE_READINESS_UNAVAILABLE", "service": service,
                          "phase": phase, "reason": reason}), file=sys.stderr)
        return set()

    def zoo(command, path):
        return subprocess.check_output(
            ["docker", "exec", *cli, command, path],
            stderr=subprocess.DEVNULL, text=True, timeout=12,
        ).splitlines()

    path = f"{namespace}/{service}"
    try:
        assignments = [line.split("|") for line in zoo("get", f"{path}/manifest")
                       if re.match(r"^P[0-9]{3}\|", line)]
        if len(assignments) != len(partitions) or {row[0] for row in assignments} != partitions:
            return unavailable("MANIFEST_PARTITIONS_INCOMPLETE")
        if any(len(row) < 6 or not re.fullmatch(r"[1-9][0-9]*", row[1]) or row[2] == row[3]
               or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", node) for node in row[2:4])
               for row in assignments):
            return unavailable("MANIFEST_ASSIGNMENT_INVALID")
        phase = "leases"
        leases, = (line[1:-1].split(", ") for line in zoo("ls", f"{path}/leases")
                   if re.fullmatch(r"\[[A-Za-z0-9_., -]*\]", line))
        healthy = [row for row in assignments if row[4:6] == ["STRICT_QUORUM", "READY"]
                   and row[2] in leases and row[3] in leases]
        ready = {row[0] for row in healthy}
        notices = [(f"poison-{part}-{owner}", part, epoch, owner, replica)
                   for part, epoch, owner, replica, *_ in healthy
                   if f"poison-{part}-{owner}" in leases]
        if not notices:
            return ready
        phase = "poison-notices"
        commands = "".join(f"get {path}/leases/{notice}\n" for notice, *_ in notices)
        output = subprocess.check_output(
            ["docker", "exec", "-i", *cli], input=commands + "quit\n",
            stderr=subprocess.DEVNULL, text=True, timeout=12,
        )
        claims = [line.split("|", 1)[0] for line in output.splitlines()
                  if re.fullmatch(r"[A-Za-z0-9+/=]+\|[A-Za-z0-9+/=]+", line)]
        if len(claims) != len(notices):
            return ready - {part for _, part, *_ in notices}
        for (_, part, epoch, owner, replica), claim in zip(notices, claims):
            # An older notice can outlive a successful return. Only an exact
            # older notice permits archiving this otherwise healthy partition.
            fields = base64.b64decode(claim, validate=True).decode("ascii").split("|")
            if (len(fields) != 8 or fields[0] != "OTC_COMMON_POISONED_PRIMARY_HANDOFF_V1"
                    or fields[1] != SERVICES[service]
                    or (fields[2], fields[4], fields[5]) != (part, owner, replica)
                    or not 0 < int(fields[3]) < int(epoch)):
                ready.discard(part)
        return ready
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return unavailable(type(error).__name__)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="the Common volume root")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--service", choices=SERVICES, help="limit this batch and its readiness check to one service")
    parser.add_argument("--max-source-bytes", type=int, default=0)
    parser.add_argument("--minimum-age-hours", type=int, default=1)
    parser.add_argument("--retention-hours", type=int,
                        help="expire superseded compressed copies after at least this many hours")
    parser.add_argument("--archive-retired-epochs", action="store_true",
                        default=os.environ.get("OTC_ARCHIVE_RETIRED_EPOCHS") == "true",
                        help="also compress older epochs in the dedicated primary snapshot catalog")
    args = parser.parse_args()
    if (not args.root.is_absolute() or args.root.resolve() != args.root
            or not args.root.is_dir() or args.max_source_bytes < 0
            or args.minimum_age_hours < 1):
        parser.error("use an absolute Common volume root, a nonnegative budget and an age of at least one hour")
    if args.retention_hours is not None and args.retention_hours < 48:
        parser.error("keep compressed snapshots for at least 48 hours")
    now = time.time()
    cutoff = now - args.minimum_age_hours * 3600
    expiry_cutoff = None if args.retention_hours is None else now - args.retention_hours * 3600
    address = os.environ.get("OTC_ARCHIVE_ZOOKEEPER")
    namespace = os.environ.get("OTC_ARCHIVE_NAMESPACE")
    services = (args.service,) if args.service else SERVICES
    if args.apply and args.service and not (address and namespace):
        parser.error("a service-scoped archive requires its original Common voter readiness check")

    def run():
        # Cold copies are outside the writer catalog. Their expiry has its own
        # pin/seal proof and must still free space if Docker/ZooKeeper is down.
        expired, expired_bytes = expire_snapshots(args.root, expiry_cutoff, args.apply, services)
        if args.apply and expired:
            print(f"Expired {expired} cold archives and released {expired_bytes} bytes", flush=True)
        checks = {}
        check_after = {}

        def check_voters(service):
            if time.monotonic() >= check_after.get(service, 0):
                checks[service] = ready_partitions(address or "", namespace or "", service)
                check_after[service] = time.monotonic() + 60
            return checks[service]

        require_health = args.apply and bool(address or namespace)
        eligible = []
        for service in services:
            if require_health:
                ready_count = len(check_voters(service))
                if not ready_count:
                    print(f"Skipped archive for {service} while its voter readiness could not be verified")
                    continue
                print(f"Archive for {service} can process {ready_count}/256 strict READY partitions")
            eligible.append(service)
        count = source_bytes = saved = 0
        for index, service in enumerate(eligible):
            remaining = args.max_source_bytes - source_bytes
            if args.max_source_bytes and remaining <= 0:
                break
            limit = max(1, remaining // (len(eligible) - index)) if args.max_source_bytes else 0
            ready = (lambda partition: partition in check_voters(service)) if require_health else None
            items, size, recovered = archive(args.root, args.apply, limit, cutoff,
                                             args.archive_retired_epochs, ready=ready,
                                             services=(service,))
            count += items
            source_bytes += size
            saved += recovered
        return count, source_bytes, saved, expired, expired_bytes

    if args.apply:
        fd = os.open(args.root / ".otc-snapshot-archive.lock",
                     os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = run()
    else:
        result = run()
    count, source_bytes, saved, expired, expired_bytes = result
    print(f"apply={args.apply} images={count} source_bytes={source_bytes} saved_bytes={saved} "
          f"expired_archives={expired} expired_bytes={expired_bytes}")


if __name__ == "__main__":
    main()

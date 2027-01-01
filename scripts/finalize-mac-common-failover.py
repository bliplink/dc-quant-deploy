#!/usr/bin/env python3
"""Seal a completed, successful Common drill against its original candidate."""
import argparse
import hashlib
import gzip
import json
import os
from pathlib import Path
import re
import struct
import sys
import zlib


DIRECTIONS = re.compile(
    r"^T554_INDEPENDENT_AB_SIGKILL_BOTH_DIRECTIONS_256_HOME_STRICT_PASS "
    r"aFailoverMs=([1-9]\d*) aHomeMs=([1-9]\d*) bFailoverMs=([1-9]\d*) bHomeMs=([1-9]\d*) "
    r"equalWal=256 equalSnapshot=256$", re.M)
THIRD = "T554_RETURNED_HOME_VOTER_THIRD_SIGKILL_256_LOCAL_PASS"
REPEATED = "T554_RETURNED_HOME_VOTER_THIRD_SIGKILL_REPEATED_HOME_256_PHYSICAL_MATCH_PASS"
INTERRUPTED = "T554_INTERRUPTED_LOCAL_TO_STRICT_SIGNED_STAGE_RESUMED_PASS"
BLOCKED_NOTICE_ACK = re.compile(
    r"^[.]*T554_BLOCKED_POISON_NOTICE_OTHER_PARTITION_PHYSICAL_HOME_ACK_PASS "
    r"blocked=(P[0-9]{3}) recovered=(P[0-9]{3})$", re.M)
COLD_TAIL_ACK = re.compile(
    r"^[.]*T554_BOTH_COLD_STRICT_TAILS_SIGNED_PREFIX_HOME_AND_BUSINESS_ACK_PASS$", re.M)
COLD_BATCH_TAIL_ACK = re.compile(
    r"^[.]*T554_BOTH_COLD_UNCERTIFIED_64_COMMAND_GROUP_RETAINED_HOME_ACK_PASS$", re.M)
NORMAL_ASYNC_ACK = re.compile(
    r"^[.]*T554_NORMAL_DUAL_ASYNC_BACKUP_OUTAGE_PRESERVES_LOCAL_ACK_PASS "
    r"sameEpoch=2 bothCommittedHeads=2 appliedOnce=true originalRisk=true$", re.M)
NORMAL_ASYNC_PIPELINE = re.compile(
    r"^[.]*T554_NORMAL_DUAL_ASYNC_64_LOCAL_ACKS_REAL_TCP_CUMULATIVE_CATCHUP_PASS "
    r"sameEpoch=2 bothCommittedHeads=65 appliedOnce=true originalRisk=true$", re.M)
NORMAL_ASYNC_KILL = re.compile(
    r"^[.]*T554_NORMAL_DUAL_ASYNC_PRIMARY_SIGKILL_AFTER_LOCAL_ACK_REAL_WITNESS_HOME_PASS "
    r"backupCommittedHead=1 abandonedLocalHead=2 originalPrimaryWalUnchanged=true "
    r"backupCommittedPrefixUnchanged=true inflightTailExcluded=true home128Each=true$", re.M)
NORMAL_ASYNC_KILL_CUMULATIVE = re.compile(
    r"^[.]*T554_NORMAL_DUAL_ASYNC_PRIMARY_SIGKILL_AFTER_LOCAL_ACK_REAL_WITNESS_HOME_PASS "
    r"backupCommittedHead=[12] originalLocalHead=2 originalPrimaryWalUnchanged=true "
    r"backupCommittedPrefixUnchanged=true uncommittedTailExcluded=true home128Each=true$", re.M)
NORMAL_ASYNC_PIPELINE_KILL = re.compile(
    r"^[.]*T554_NORMAL_DUAL_ASYNC_64_PRIMARY_SIGKILL_REAL_WITNESS_HOME_PASS "
    r"backupCommittedHead=([1-9][0-9]*) originalLocalHead=65 originalPrimaryWalUnchanged=true "
    r"backupCommittedPrefixUnchanged=true uncommittedTailExcluded=true home128Each=true$", re.M)
NORMAL_ASYNC_GROUPS_KILL = re.compile(
    NORMAL_ASYNC_PIPELINE_KILL.pattern.replace("ASYNC_64_PRIMARY", "ASYNC_GROUPS_8X8_PRIMARY"), re.M)
NORMAL_ASYNC_BACKUP_EXPIRY = re.compile(
    r"^[.]*T554_NORMAL_DUAL_ASYNC_BACKUP_EXPIRY_PRESERVES_ACK_AND_CONTINUES_PASS$", re.M)
NORMAL_ASYNC_MIXED_STRICT_TAIL = re.compile(
    r"^[.]*T554_NORMAL_DUAL_ASYNC_BACKUP_EXPIRY_PRESERVES_ACK_AND_EXCLUDES_STRICT_TAIL_PASS$", re.M)


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def evidence_hashes(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Common physical evidence directory is missing or unsafe")
    paths = sorted(directory.rglob("*"))
    if any(path.is_symlink() or path.suffix in {".pk8", ".hmac"} for path in paths):
        raise ValueError("Common physical evidence contains an unsafe path or private identity")
    return {str(path.relative_to(directory)): sha(path) for path in paths if path.is_file()}


def verify_normal_async_primary_prefixes(directory):
    original = (directory / "a-original-local-acked.wal").read_bytes()
    prefix = (directory / "b-original-committed-prefix.wal").read_bytes()
    primary = (directory / "data-a/DemoSvr/DemoSvrA/P000/epoch-2/business.wal").read_bytes()
    backup = (directory / "data-b/DemoSvr/DemoSvrB/P000/epoch-2/business.wal").read_bytes()
    if (not prefix or len(original) <= len(prefix) or not original.startswith(prefix)
            or primary != original or backup not in (prefix, original)
            or not (directory / "a-home-business-proof").is_file()):
        raise ValueError("Common async original committed prefix or excluded in-flight tail proof is invalid")
    frontier = directory / "authenticated-fixture-frontier-P000-2.txt"
    if frontier.exists():
        parsed = re.fullmatch(r"head=([12]) sha256=([a-f0-9]{64})\n", frontier.read_text())
        if not parsed:
            raise ValueError("Missing exact authenticated async recovery frontier")
        head = int(parsed[1])
        committed = prefix if head == 1 else original
        if (hashlib.sha256(committed).hexdigest() != parsed[2]
                or head == 2 and backup != original):
            raise ValueError("Async recovery frontier differs from its actual committed bytes")
        stream = directory / "data-b/DemoSvr/DemoSvrB/P000/epoch-2/commit-index/commits.wal"
        raw = stream.read_bytes()
        if len(raw) < 8 or struct.unpack_from(">II", raw) != (0x4f544353, 2):
            raise ValueError("Async recovery did not retain its cumulative commit stream")
        cursor, prior, highest = 8, 0, None
        while cursor < len(raw):
            if len(raw) - cursor < 8:
                raise ValueError("Async qualification requires a complete original commit stream")
            size, crc = struct.unpack_from(">II", raw, cursor)
            record = raw[cursor + 8:cursor + 8 + size]
            if not 10 <= size <= 32768 or len(record) != size or zlib.crc32(record) != crc:
                raise ValueError("Changed async cumulative commit record")
            if struct.unpack_from(">II", record) != (0x4f544357, 2):
                raise ValueError("Wrong async cumulative commit model")
            offset = 10 + struct.unpack_from(">H", record, 8)[0]
            if len(record) < offset + 26:
                raise ValueError("Truncated async cumulative commit metadata")
            epoch, sequence, previous = struct.unpack_from(">qqq", record, offset)
            sha_length = struct.unpack_from(">H", record, offset + 24)[0]
            prefix_sha = record[offset + 26:offset + 26 + sha_length]
            if epoch != 2 or sequence != prior + 1 or previous != prior or sequence > 2:
                raise ValueError("Async original cumulative commit chain changed")
            prior, highest = sequence, prefix_sha
            cursor += size + 8
        if prior != head or highest != parsed[2].encode("ascii"):
            raise ValueError("Reported async recovery frontier is not the original persisted head")


def verify_live_role_census(directory):
    sessions = []
    for node in ("DemoSvrA", "DemoSvrB"):
        proof = (directory / (node + ".actual-role-proof")).read_text()
        match = re.fullmatch(r"session=([1-9]\d*) roles=256 writers=128\n", proof)
        if not match:
            raise ValueError("Returned Common voter lacks all actual physical roles and writers")
        sessions.append(match[1])
    if (sessions[0] == sessions[1]
            or (directory / "voter-states-before-cleanup.txt").read_text()
               != "survivor=alive returned=alive stableMillis=2000\n"):
        raise ValueError("Returned Common voters did not retain independent stable live processes")


def verify_nonempty_strict_home_predecessor(directory, require_local_predecessor=False):
    """Audit the genuine intermediate quorum commit and returned registry read.
    This only checks artifacts from the preceding physical Java fault drill."""
    ack = (directory / 'a-intermediate-strict-ack').read_text().splitlines()
    if (len(ack) != 3 or ack[0] != 'epoch=4 quorumDurable=true'
            or not re.fullmatch(r'sequence=[1-9][0-9]*', ack[1])
            or ack[2] != 'sha256=' + hashlib.sha256(bytes((12, 34, 56))).hexdigest()):
        raise ValueError('Missing original intermediate strict quorum ACK')
    sequence = int(ack[1].split('=')[1])
    if require_local_predecessor:
        local = (directory / 'a-intermediate-local-ack').read_text().splitlines()
        if (len(local) != 3 or local[0] != 'epoch=3 quorumDurable=false rpoRisk=true'
                or not re.fullmatch(r'sequence=[1-9][0-9]*', local[1])
                or local[2] != 'sha256=' + hashlib.sha256(bytes((77, 11, 22))).hexdigest()):
            raise ValueError('Home probe lacks its actual preceding LOCAL receipt')
    history = (directory / 'b-intermediate-strict-history-proof').read_text().splitlines()
    if history != ['partition=P128 originalEpoch=4 currentEpoch=5', ack[1], ack[2],
                   'registry=actual originalQuorumAck=true replayedBeforeHomeWrite=true']:
        raise ValueError('Returned Home registry did not read the original intermediate strict commit')
    copies = []
    for side, node in (('a', 'DemoSvrA'), ('b', 'DemoSvrB')):
        old = directory / ('data-' + side) / 'DemoSvr' / node / 'P128/epoch-4'
        raw = (old / 'business.wal').read_bytes()
        cursor, count = 0, 0
        while cursor < len(raw):
            if len(raw) - cursor < 28:
                raise ValueError('Truncated intermediate strict WAL')
            magic, epoch, seq, size, crc = struct.unpack_from('>IqqII', raw, cursor)
            payload = raw[cursor + 28:cursor + 28 + size]
            if (magic != 0x43425731 or epoch != 4 or seq != count + 1
                    or payload != bytes((12, 34, 56)) or size != 3
                    or zlib.crc32(struct.pack('>qq', epoch, seq) + payload) != crc):
                raise ValueError('Changed intermediate strict WAL coordinates or payload')
            cursor += 28 + size
            count += 1
        records = cumulative_record_metadata((old / 'commit-index/commits.wal').read_bytes(),
                                             4, 'P128', {'DemoSvrA', 'DemoSvrB'})
        if (count < sequence or not records or records[-1] != (count, hashlib.sha256(raw).hexdigest())):
            raise ValueError('Intermediate quorum ACK lacks its original complete committed prefix')
        copies.append(raw)
    if copies[0] != copies[1]:
        raise ValueError('Intermediate strict predecessor physical copies differ')


def cumulative_record_metadata(raw, epoch, partition, nodes, rebased_head=None, certificates=None):
    """Check the actual model and chain after Java's RSA verification.
    This metadata audit cannot authorize a commit, an ACK or READY."""
    if len(raw) < 8 or struct.unpack_from(">II", raw) != (0x4f544353, 2):
        raise ValueError("Actual runtime did not use the cumulative V2 stream")
    def utf(data, offset):
        if len(data) - offset < 2:
            raise ValueError("Truncated cumulative metadata string")
        size = struct.unpack_from(">H", data, offset)[0]
        if len(data) - offset - 2 < size:
            raise ValueError("Truncated cumulative metadata value")
        return data[offset + 2:offset + 2 + size].decode("ascii"), offset + 2 + size
    position, previous, previous_hash, records = 8, 0, "GENESIS", []
    while position < len(raw):
        if len(raw) - position < 8:
            raise ValueError("Incomplete actual runtime commit stream")
        size, crc = struct.unpack_from(">II", raw, position)
        body = raw[position + 8:position + 8 + size]
        if not 10 <= size <= 32768 or len(body) != size or zlib.crc32(body) != crc:
            raise ValueError("Changed actual cumulative frame")
        if struct.unpack_from(">II", body) != (0x4f544357, 2):
            raise ValueError("Legacy evidence found in cumulative runtime")
        member, offset = utf(body, 8)
        if not re.fullmatch(r"[a-f0-9]{64}", member) or len(body) - offset < 24:
            raise ValueError("Invalid cumulative runtime membership")
        e, seq, prior = struct.unpack_from(">qqq", body, offset)
        prefix, offset = utf(body, offset + 24)
        prior_hash, offset = utf(body, offset)
        bounded_step = previous < seq <= previous + 64
        if not records and rebased_head is not None:
            bounded_step = seq == rebased_head
        if (e != epoch or not bounded_step or prior != previous
                or prior_hash != previous_hash or not re.fullmatch(r"[a-f0-9]{64}", prefix)
                or len(body) - offset < 4 or struct.unpack_from(">I", body, offset)[0] != 2):
            raise ValueError("Cumulative runtime chain or original frontier mismatch")
        offset += 4
        voters, original_votes = set(), []
        for _ in range(2):
            if len(body) - offset < 4:
                raise ValueError("Missing actual cumulative voter")
            count = struct.unpack_from(">I", body, offset)[0]
            vote = body[offset + 4:offset + 4 + count]
            offset += 4 + count
            if not 4 <= count <= 4096 or len(vote) != count or struct.unpack_from(">I", vote)[0] != 2:
                raise ValueError("Actual cumulative WAL vote has another signing model")
            node, at = utf(vote, 4)
            part, at = utf(vote, at)
            if len(vote) - at < 16:
                raise ValueError("Truncated cumulative voter frontier")
            ve, vs = struct.unpack_from(">qq", vote, at)
            vh, at = utf(vote, at + 16)
            vm, at = utf(vote, at)
            if len(vote) - at < 4:
                raise ValueError("Missing original cumulative voter signature")
            signature = struct.unpack_from(">I", vote, at)[0]
            if (node not in nodes or node in voters or part != partition or (ve, vs) != (epoch, seq)
                    or vh != prefix or vm != member or not 0 < signature <= 1024
                    or len(vote) != at + 4 + signature):
                raise ValueError("Actual cumulative voter metadata does not bind its original commit")
            voters.add(node)
            original_votes.append(vote)
        if voters != nodes or offset != len(body):
            raise ValueError("Incomplete or trailing cumulative physical evidence")
        records.append((seq, prefix))
        if certificates is not None:
            certificates.append((member, e, seq, prefix, tuple(original_votes)))
        previous, previous_hash = seq, hashlib.sha256(body).hexdigest()
        position += size + 8
    return records


def verify_cumulative_runtime_evidence(directory):
    indexes = {}
    for side in ("a", "b"):
        files = list(directory.glob("data-" + side + "/*/*/P[0-9][0-9][0-9]/epoch-2/commit-index/commits.wal"))
        if ({p.parents[2].name for p in files} != {"P%03d" % i for i in range(256)}
                or len(files) != 256 or len({p.parents[3].name for p in files}) != 1):
            raise ValueError("Full actual runtime lacks 256 original cumulative indexes per voter")
        indexes[side] = files
    nodes = {files[0].parents[3].name for files in indexes.values()}
    if len(nodes) != 2:
        raise ValueError("Cumulative runtime needs two actual physical voter identities")
    nonempty, record_count = 0, 0
    for files in indexes.values():
        for stream in files:
            epoch, part = stream.parents[1], stream.parents[2].name
            if (stream.is_symlink() or {p.name for p in stream.parent.iterdir()} != {".commit-writer.lock", "commits.wal"}
                    or any((epoch / old).exists() for old in ("custody/head.bin", "custody-ledger/receipt-quorum.bin"))):
                raise ValueError("Cumulative runtime mixed legacy commit evidence")
            records = cumulative_record_metadata(stream.read_bytes(), 2, part, nodes)
            nonempty += bool(records)
            record_count += len(records)
            remaining = dict(records)
            digest, sequence = hashlib.sha256(), 0
            with (epoch / "business.wal").open("rb") as original:
                while True:
                    header = original.read(28)
                    if not header:
                        break
                    if len(header) != 28:
                        raise ValueError("Actual original runtime WAL has an incomplete frame")
                    magic, e, seq, size, crc = struct.unpack(">IqqII", header)
                    if magic != 0x43425731 or e != 2 or seq != sequence + 1 or not 0 < size <= 1024 * 1024:
                        raise ValueError("Actual original runtime WAL framing changed")
                    payload = original.read(size)
                    if len(payload) != size or zlib.crc32(struct.pack(">qq", e, seq) + payload) != crc:
                        raise ValueError("Actual original runtime WAL CRC changed")
                    digest.update(header); digest.update(payload); sequence = seq
                    if seq in remaining and remaining.pop(seq) != digest.hexdigest():
                        raise ValueError("Actual cumulative runtime index differs from original WAL")
            if remaining:
                raise ValueError("Actual cumulative runtime index exceeds its physical WAL")
    if nonempty < 2:
        raise ValueError("Actual cumulative runtime has not physically committed business on both copies")
    return {"model": "CUMULATIVE_V2", "original_epoch2_indexes": 512,
            "nonempty_indexes": nonempty, "verified_metadata_records": record_count,
            "nodes": sorted(nodes), "raw_wal_prefixes_matched": True,
            "scope": "Actual process artifacts; RSA/role/fencing proof remains the preceding real Java drill."}


def verify_cold_batch_prefixes(directory):
    """Consistency audit after the real Java RSA/fencing drill, not an
    independent signature verifier or a substitute for that successful drill."""
    originals = []
    for side, node in (("a", "DemoSvrA"), ("b", "DemoSvrB")):
        epoch = directory / ("data-" + side) / "DemoSvr" / node / "P000/epoch-4"
        raw = (epoch / "business.wal").read_bytes()
        position, first_end = 0, 0
        for sequence in range(1, 66):
            if len(raw) - position < 28:
                raise ValueError("Missing original cold batch WAL frame")
            magic, old_epoch, seq, size, crc = struct.unpack_from(">IqqII", raw, position)
            payload = raw[position + 28:position + 28 + size]
            if (magic != 0x43425731 or old_epoch != 4 or seq != sequence
                    or not 0 < size <= 1024 * 1024 or len(payload) != size
                    or zlib.crc32(struct.pack(">qq", old_epoch, seq) + payload) != crc
                    or payload != (bytes((5, 3, 5)) if sequence == 1 else bytes((99, 98, 97)))):
                raise ValueError("Changed or invalid original cold batch WAL bytes")
            position += 28 + size
            if sequence == 1:
                first_end = position
        if position != len(raw):
            raise ValueError("Cold batch tail exceeds its exact 64-command bound")
        prefix = hashlib.sha256(raw[:first_end]).hexdigest()
        commit = (epoch / "commit-index/commits.wal").read_bytes()
        if len(commit) < 16 or struct.unpack_from(">II", commit) != (0x4f544353, 2):
            raise ValueError("Missing cumulative commit stream for cold batch")
        size, crc = struct.unpack_from(">II", commit, 8)
        record = commit[16:]
        if not 0 < size <= 32768 or len(record) != size or zlib.crc32(record) != crc:
            raise ValueError("Invalid cold batch original cumulative commit record")
        if len(record) < 10 or struct.unpack_from(">II", record) != (0x4f544357, 2):
            raise ValueError("Wrong cold batch cumulative proof model")
        membership_length = struct.unpack_from(">H", record, 8)[0]
        offset = 10 + membership_length
        if len(record) < offset + 26 or struct.unpack_from(">qqq", record, offset) != (4, 1, 0):
            raise ValueError("Uncertified cold batch tail became a cumulative commit")
        sha_length = struct.unpack_from(">H", record, offset + 24)[0]
        if record[offset + 26:offset + 26 + sha_length] != prefix.encode("ascii"):
            raise ValueError("Cold batch committed prefix differs from original WAL")
        originals.append((raw, commit, prefix))
    if originals[0] != originals[1]:
        raise ValueError("Cold batch physical originals differ between voters")
    expected = "committed=1 originalA=65 originalB=65 sha256=" + originals[0][2] + "\n"
    if (directory / "authenticated-fixture-prefix-P000-4.txt").read_text() != expected:
        raise ValueError("Missing authenticated cold batch recovery frontier")
    for name in ("a-cold-home-business-proof", "b-cold-home-business-proof"):
        if not (directory / name).is_file():
            raise ValueError("Cold batch did not prove both actual recovered business roles")


def async_pipeline_frame_ends(raw, expected_frames=65):
    position, ends = 0, {}
    for sequence in range(1, expected_frames + 1):
        if len(raw) - position < 28:
            raise ValueError("Incomplete original async pipeline WAL")
        magic, e, seq, size, crc = struct.unpack_from(">IqqII", raw, position)
        payload = raw[position + 28:position + 28 + size]
        if (magic != 0x43425731 or e != 2 or seq != sequence or not 0 < size <= 1024 * 1024
                or len(payload) != size or zlib.crc32(struct.pack(">qq", e, seq) + payload) != crc
                or payload != (bytes((5, 3, 5)) if sequence == 1 else bytes((99, 98, 97)))):
            raise ValueError("Async pipeline original sequence or payload changed")
        position += 28 + size
        ends[sequence] = position
    if position != len(raw):
        raise ValueError("Async pipeline exceeded its original 64-command suffix")
    return ends

UNEQUAL_RETIRED = "T554_UNEQUAL_RAW_TAILS_RETAINED_WITHOUT_MAINTENANCE_RESCAN_PASS"


def verify_unequal_retired_tails(directory, log):
    """P003 has one uncommitted record on A. Its physical bytes must survive
    and neither durable index may advance beyond the common first frame."""
    if len(re.findall(r"^[.]*" + UNEQUAL_RETIRED + "$", log, re.M)) != 1:
        raise ValueError("Missing independent unequal-tail maintenance evidence")
    first = None
    for side, node, count in (("a", "DemoSvrA", 2), ("b", "DemoSvrB", 1)):
        epoch = directory / ("data-" + side) / "DemoSvr" / node / "P003/epoch-2"
        raw = (epoch / "business.wal").read_bytes()
        ends = async_pipeline_frame_ends(raw, count)
        if first is None:
            first = raw[:ends[1]]
        if raw[:ends[1]] != first:
            raise ValueError("Retired replicas do not share the original committed prefix")
        records = cumulative_record_metadata((epoch / "commit-index/commits.wal").read_bytes(),
                                               2, "P003", {"DemoSvrA", "DemoSvrB"})
        if records != [(1, hashlib.sha256(first).hexdigest())]:
            raise ValueError("Retired unequal tail changed the original certified boundary")


def verify_async_pipeline_prefixes(directory):
    """Post-drill byte/model audit only; original Java validates RSA and grants."""
    originals = []
    for side, node in (("a", "DemoSvrA"), ("b", "DemoSvrB")):
        epoch = directory / ("data-" + side) / "DemoSvr" / node / "P000/epoch-2"
        raw = (epoch / "business.wal").read_bytes()
        ends = async_pipeline_frame_ends(raw)
        commit = (epoch / "commit-index/commits.wal").read_bytes()
        heads = cumulative_record_metadata(commit, 2, "P000", {"DemoSvrA", "DemoSvrB"})
        if (not heads or heads[-1][0] != 65
                or any(seq not in ends or hashlib.sha256(raw[:ends[seq]]).hexdigest() != prefix
                       for seq, prefix in heads)):
            raise ValueError("Async pipeline cumulative proof does not cover original bytes")
        originals.append((raw, commit))
    if originals[0] != originals[1]:
        raise ValueError("Async pipeline actual physical copies differ")


def verify_async_pipeline_primary_prefixes(directory):
    """Supplement the real Java full-queue crash proof with original-byte checks."""
    original = (directory / 'a-original-local-acked.wal').read_bytes()
    ends = async_pipeline_frame_ends(original)
    prefix = (directory / 'b-original-committed-prefix.wal').read_bytes()
    if prefix != original[:ends[1]] or not (directory / 'a-home-business-proof').is_file():
        raise ValueError('Full queue lacks its original quorum prefix or recovered business proof')
    receipt = (directory / 'a-local-acked-before-peer').read_text().strip()
    if receipt != 'LOCAL_DURABLE_ASYNC P000 2 65 rpoRisk=true':
        raise ValueError('Full queue lacks all 64 original LOCAL acknowledgments')
    frontier = re.fullmatch(r'head=([1-9][0-9]*) sha256=([a-f0-9]{64})\n',
                            (directory / 'authenticated-fixture-frontier-P000-2.txt').read_text())
    if not frontier or int(frontier[1]) not in ends:
        raise ValueError('Full queue lacks an authenticated bounded backup frontier')
    for side, node in (('a', 'DemoSvrA'), ('b', 'DemoSvrB')):
        epoch = directory / ('data-' + side) / 'DemoSvr' / node / 'P000/epoch-2'
        raw = (epoch / 'business.wal').read_bytes()
        if side == 'a':
            if raw != original:
                raise ValueError('Full queue original primary WAL changed after its crash')
        elif (len(raw) not in ends.values() or raw != original[:len(raw)]
              or len(raw) < ends[int(frontier[1])]):
            raise ValueError('Full queue backup has a foreign, incomplete or missing original prefix')
        records = cumulative_record_metadata((epoch / 'commit-index/commits.wal').read_bytes(),
                                              2, 'P000', {'DemoSvrA', 'DemoSvrB'})
        if (not records or any(seq not in ends or ends[seq] > len(raw)
                              or hashlib.sha256(raw[:ends[seq]]).hexdigest() != digest
                              for seq, digest in records)):
            raise ValueError('Full queue actual commit index differs from its original WAL')
        if side == 'b' and records[-1] != (int(frontier[1]), frontier[2]):
            raise ValueError('Full queue recovery frontier differs from its original persisted head')


def verify_grouped_async_primary_crash(directory, log):
    """Check the eight signed reads and the actual recovered RF2 prefix independently."""
    markers = NORMAL_ASYNC_GROUPS_KILL.findall(log)
    if len(markers) != 1 or int(markers[0]) not in range(1, 66, 8):
        raise ValueError("Missing grouped crash proof or partial group at backup")
    verify_async_pipeline_primary_prefixes(directory)
    if (directory / "a-grouped-local-heads").read_text() != "".join(
            f"{head}\n" for head in range(9, 66, 8)):
        raise ValueError("Missing one or more original LOCAL group boundaries")
    frontier = (directory / "authenticated-fixture-frontier-P000-2.txt").read_text()
    if not frontier.startswith(f"head={markers[0]} "):
        raise ValueError("Grouped crash marker differs from authenticated backup prefix")


def declared_junit_tests(source):
    return len(re.findall(r"^\s*@Test(?=\s|\(|$)", source, re.M))


def read_restarted_wal(current, old, asymmetric, side):
    """Join only the real fixture's complete one- or two-frame cold WAL."""
    retired = old / "business.wal.segments"
    suffixes = current / "business.wal.segments"
    anchor = current / "business.wal"
    if (retired.exists() or retired.is_symlink() or suffixes.is_symlink()
            or anchor.is_symlink() or not anchor.is_file() or anchor.stat().st_size > 1024 * 1024):
        raise ValueError("Unsafe or unreclaimed physical WAL in cold restart evidence")
    data = anchor.read_bytes()
    if suffixes.exists():
        part = suffixes / "31.wal"
        if (len(data) != 31 or not suffixes.is_dir() or list(suffixes.iterdir()) != [part]
                or part.is_symlink() or not part.is_file() or part.stat().st_size != 31):
            raise ValueError("Unexpected cold segment boundary")
        data += part.read_bytes()
    if asymmetric and (len(data) != 62 or (side == "b") != suffixes.exists()):
        raise ValueError("Asymmetric physical WAL layout not preserved through restart")
    return data


def verify_automatic_wal_reclaim(directory, require_concurrent_read=False,
                                 original_epoch=2, restart_epoch=4, restart_head=2,
                                 original_head=1, rebased=False, segmented=False, expired=False):
    """Audit physical compressed originals and post-cold-restart commits.
    Java's independent RSA/fencing drill remains the authority; this file
    consistency check alone cannot produce a P0 success or grant."""
    copies = []
    for side, node in (("a", "DemoSvrA"), ("b", "DemoSvrB")):
        root = directory / ("data-" + side) / "DemoSvr" / node / "P000"
        old, current = root / ("epoch-" + str(original_epoch)), root / ("epoch-" + str(restart_epoch))
        if (old / "business.wal").exists() or (old / "business.wal").is_symlink():
            raise ValueError("Automatic WAL reclaim did not remove the retired raw copy")
        archives = list((old / "sealed-wal-history").glob("*.wal.gz"))
        if expired:
            archive_dir = old / "sealed-wal-history"
            if (not archive_dir.is_dir() or archive_dir.is_symlink() or any(archive_dir.iterdir())):
                raise ValueError("Expired strict archive still present or directory missing")
            raw = (directory / ("pre-reclaim-" + side + ".wal")).read_bytes()
        else:
            if len(archives) != 1 or archives[0].is_symlink():
                raise ValueError("Automatic WAL reclaim lacks one original compressed copy")
            with gzip.open(archives[0], "rb") as source:
                raw = source.read(1024 * 1024 + 1)
        if not 0 < len(raw) <= 1024 * 1024:
            raise ValueError("Unexpected automatic reclaim fixture WAL size")
        if len(raw) < 28:
            raise ValueError("Truncated reclaimed original frame")
        position, first_payload = 0, None
        for expected_seq in range(1, original_head + 1):
            if len(raw) - position < 28:
                raise ValueError("Truncated reclaimed original frame")
            magic, epoch, sequence, size, crc = struct.unpack_from(">IqqII", raw, position)
            payload = raw[position + 28:position + 28 + size]
            if (magic != 0x43425731 or epoch != original_epoch or sequence != expected_seq
                    or not 0 < size <= 1024 * 1024 or len(payload) != size
                    or zlib.crc32(struct.pack(">qq", epoch, sequence) + payload) != crc):
                raise ValueError("Reclaimed original frame identity/CRC differs")
            if first_payload is None:
                first_payload = payload
            position += 28 + size
        if position != len(raw):
            raise ValueError("Reclaimed history exceeds its original committed frontier")
        prefix = hashlib.sha256(raw).hexdigest()
        if not expired and archives[0].name != "P000-epoch" + str(original_epoch) + "-seq" + str(original_head) + "-" + prefix + ".wal.gz":
            raise ValueError("Compressed original lost its certified coordinates")
        live = read_restarted_wal(current, old, segmented, side)
        for epoch, data, expected_head in ((old, raw, original_head), (current, live, restart_head)):
            coordinate = original_epoch if epoch == old else restart_epoch
            records = cumulative_record_metadata((epoch / "commit-index/commits.wal").read_bytes(),
                                                coordinate, "P000", {"DemoSvrA", "DemoSvrB"},
                                                rebased_head=original_head if rebased and epoch == old else None)
            if not records or records[-1] != (expected_head, hashlib.sha256(data).hexdigest()):
                raise ValueError("Reclaimed history or cold restart WAL differs from the committed frontier")
        copies.append((raw, live))
    if copies[0] != copies[1]:
        raise ValueError("Automatic WAL reclaim physical voters disagree")
    proof = {"original_epoch": original_epoch, "original_head": original_head, "cold_restart_epoch": restart_epoch,
            "cold_restart_committed_head": restart_head, "original_wal_sha256": hashlib.sha256(copies[0][0]).hexdigest(),
            "post_restart_wal_sha256": hashlib.sha256(copies[0][1]).hexdigest()}
    if require_concurrent_read:
        if original_epoch != 2:
            raise ValueError("Original concurrent-read proof is scoped to Epoch 2")
        match = re.fullmatch(r"currentReads=([1-9][0-9]*) archivedReads=([1-9][0-9]*) "
                             r"epoch=2 sequence=1 sha256=([a-f0-9]{64}) "
                             r"rawA=false rawB=false registry=actual\n",
                             (directory / "a-concurrent-retired-archive-read-proof").read_text())
        if not match or int(match[1]) < 2 or match[3] != hashlib.sha256(first_payload).hexdigest():
            raise ValueError("Missing actual registry reads across physical raw-WAL reclaim")
        proof['concurrent_registry_reads'] = {'current': int(match[1]), 'archived': int(match[2])}
    return proof


def verify_interrupted_wal_reclaim(log):
    """One physical interrupted cleanup between live reads and both cold replays."""
    positions = []
    for marker in ("T554_SEGMENTED_INDEX_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM_PASS",
                   "T554_SEGMENTED_INTERRUPTED_UNLINK_AUTOMATIC_RESUME_PASS",
                   "T554_SEGMENTED_INDEX_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK_PASS"):
        found = list(re.finditer(r"^[.]*" + marker + "$", log, re.M))
        if len(found) != 1:
            raise ValueError("Interrupted WAL reclamation requires a unique physical retry and cold replay")
        positions.append(found[0].start())
    if positions != sorted(positions):
        raise ValueError("Interrupted WAL reclamation evidence is out of order")
    return True


def verify_archive_expiry(directory, log):
    offset = -1
    for event in ("EXPIRY_INDEX_REBASED", "EXPIRE_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM",
                  "EXPIRE_AUTOMATIC_STRICT_RAW_RECLAIM_BOTH_AUTHENTICATED_HISTORIES_PRESERVED",
                  "EXPIRE_LAGGING_CONSUMER_BLOCKS_THEN_DUAL_ARCHIVE_EXPIRY",
                  "EXPIRE_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK"):
        markers = list(re.finditer(r"^[.]*T554_" + event + "_PASS$", log, re.M))
        if len(markers) != 1 or markers[0].start() <= offset:
            raise ValueError("Incomplete or unordered archive expiry evidence")
        offset = markers[0].start()
    if (directory / "consumer-e4").read_text() != "4":
        raise ValueError("Consumer did not durably advance to E4")
    for side in ("a", "b"):
        for name in ("-consumer-behind", "-compact-cold-proof"):
            if not (directory / (side + name)).is_file():
                raise ValueError("Missing physical consumer lag or restart evidence")
        node = "DemoSvr" + side.upper()
        events = (directory / (node + ".before-expiry-restart.log")).read_text()
        if len(re.findall(r"^COMMON_RETIRED_STRICT_ARCHIVE_EXPIRED service=DemoSvr node=" + node
                          + r" partition=P000 bytes=[1-9][0-9]*$", events, re.M)) != 1:
            raise ValueError("Missing per-voter archive expiry")
    proof = verify_retired_index_compaction(directory, expired=True)
    proof.update(consumer_epoch=4, expired_copies=2)
    return proof


def verify_retired_index_compaction(directory, segmented=False, expired=False):
    """Retain both original RSA vote payloads after real live/cold Java checks."""
    expected_a, expected_b = ("62", "31") if segmented else ("0", "2480")
    if ((directory / "DemoSvrA.rotation-bytes").read_text() != expected_a
            or (directory / "DemoSvrB.rotation-bytes").read_text() != expected_b):
        raise ValueError("Retired index drill lacks the original one-sided rotation settings")
    proof = verify_automatic_wal_reclaim(directory, True, original_head=80, rebased=True, segmented=segmented, expired=expired)
    sizes, originals = [], []
    for side, node in (("a", "DemoSvrA"), ("b", "DemoSvrB")):
        before = (directory / ("pre-reclaim-" + side + "-index/commits.wal")).read_bytes()
        after = (directory / ("data-" + side) / "DemoSvr" / node
                 / "P000/epoch-2/commit-index/commits.wal").read_bytes()
        old_votes, new_votes = [], []
        old = cumulative_record_metadata(before, 2, "P000", {"DemoSvrA", "DemoSvrB"}, certificates=old_votes)
        new = cumulative_record_metadata(after, 2, "P000", {"DemoSvrA", "DemoSvrB"},
                                         rebased_head=80, certificates=new_votes)
        if (len(before) <= 65552 or not 0 < len(after) < len(before)
                or len(old) != 80 or len(new) != 1 or old[-1] != new[0]
                or old_votes[-1] != new_votes[0]):
            raise ValueError("Retired index changed the original head votes or retained the redundant chain")
        raw = (directory / ("pre-reclaim-" + side + ".wal")).read_bytes()
        if hashlib.sha256(raw).hexdigest() != proof['original_wal_sha256']:
            raise ValueError("Retired index drill changed its original physical WAL")
        sizes.extend((len(before), len(after)))
        originals.append(old_votes[-1])
        proof[side] = {'original_bytes': len(before), 'compacted_bytes': len(after),
                       'original_sha256': hashlib.sha256(before).hexdigest(),
                       'compacted_sha256': hashlib.sha256(after).hexdigest()}
    expected = ("epoch=2 head=80 originalA=%d compactA=%d originalB=%d compactB=%d "
                "originalVotes=true rawA=false rawB=false\n") % tuple(sizes)
    if (originals[0] != originals[1]
            or (directory / "retired-index-compaction-proof.txt").read_text() != expected):
        raise ValueError("Retired index physical voters disagree or lack their original size proof")
    return proof


def verify_one_sided_wal_reclaim(directory, require_concurrent_read=False):
    if ((directory / "DemoSvrA.rotation-bytes").read_text() != "0"
            or (directory / "DemoSvrB.rotation-bytes").read_text() != "31"):
        raise ValueError("One-sided WAL rotation did not retain the actual zero-threshold peer")
    return verify_automatic_wal_reclaim(directory, require_concurrent_read)


def verify_successive_wal_reclaim(directory):
    if ((directory / "DemoSvrA.rotation-bytes").read_text() != "0"
            or (directory / "DemoSvrB.rotation-bytes").read_text() != "31"
            or (directory / "a-successive-archive-read-proof").read_text()
                != "epochs=2,4 heads=1,1 currentEpoch=6 rawA=false rawB=false registry=actual\n"):
        raise ValueError("Successive reclaim lacks original rotation settings and actual historical reads")
    return {"first": verify_automatic_wal_reclaim(directory, True, 2, 6, 1),
            "second": verify_automatic_wal_reclaim(directory, False, 4, 6, 1)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("result", type=Path)
    args = parser.parse_args()
    candidate, result, digest = args.candidate, args.result, args.sha256
    if not candidate.is_absolute() or not result.is_absolute() or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Expected absolute evidence directories and exact Common SHA256")
    revision = (candidate / "commit.sha").read_text().strip()
    identity_lines = (result / "candidate.env").read_text().splitlines()
    if (not re.fullmatch(r"[a-f0-9]{40}", revision) or len(identity_lines) != 3
            or identity_lines[:2] != [f"common_revision={revision}", f"common_sha256={digest}"]
            or not re.fullmatch(r"fixture_revision=[a-f0-9]{40}", identity_lines[2])
            or sha(candidate / "common-tested-class-bytes.jar") != digest or sha(result / "common.jar") != digest):
        raise ValueError("Physical run does not use the original Common candidate")
    main_source = [line for line in (candidate / "source.sha256").read_text().splitlines()
                   if re.fullmatch(r"[a-f0-9]{64}  (?:pom\.xml|src/main/.+)", line)]
    if (len(main_source) < 2 or main_source != (result / "main-source.sha256").read_text().splitlines()
            or "[INFO] BUILD SUCCESS" not in (result / "fixture-build.log").read_text().splitlines()):
        raise ValueError("Physical fixture source or compilation is not verified")
    transcript = result / "failover.log"
    log_bytes = transcript.read_bytes()
    log = log_bytes.decode("utf-8")
    both = list(DIRECTIONS.finditer(log))
    lines = log.splitlines()
    if (len(both) != 1 or lines.count(THIRD) != 1 or lines.count(REPEATED) != 1
            or lines.count("OK (1 test)") != 1 or "FAILURES!!!" in log or not re.search(r"^Time: [\d,.]+$", log, re.M)
            or not log.find(THIRD) < log.find(REPEATED) < log.find("OK (1 test)")
            or both[0].start() >= log.find(THIRD)):
        raise ValueError("Common physical test is incomplete or unsuccessful")
    unequal_retained = False
    poison_source = result / "source/src/test/java/com/app/common/replication/CommonCertifiedLivePoisonRecoveryTest.java"
    poison_evidence = {}
    wal_reclaim = None
    concurrent_read = False
    if poison_source.is_file():
        mixed_strict_tail = "a-async-strict-tail-home-proof" in poison_source.read_text()
        poison_tests = declared_junit_tests(poison_source.read_text())
        poison_success = f"OK ({poison_tests} tests)"
        if poison_tests < 5 or lines.count(poison_success) != 1 or log.find(poison_success) >= both[0].start():
            raise ValueError("Common live poison and interrupted physical voter recovery tests are incomplete")
        evidence_root = result / "process-evidence-live-poison"
        scenarios = ["single", "repeated", "successor-restart-e3", "successor-restart-e5", "owner-restart-e3"]
        if "signedRecoveringPartitionCannotBlockAnotherPhysicalTakeoverAndReturn" in poison_source.read_text():
            scenarios.append("held-signed-stage")
            home = result / "process-evidence"
            manifest = (home / "final-manifest.txt").read_text().splitlines()
            header = re.fullmatch(r"NPC2\|([1-9][0-9]*)\|([1-9][0-9]*)", manifest[0]) if manifest else None
            stats = dict(line.split("=", 1) for line in (home / "final-control-stats.txt").read_text().splitlines())
            revisions = (home / "final-partition-revisions.txt").read_text().splitlines()
            if (not header or len(manifest) != 257 or len(revisions) != 257
                    or [row.split("|", 1)[0] for row in revisions[1:]] != [f"P{i:03d}" for i in range(256)]
                    or len({row.split("|", 1)[0] for row in manifest[1:]}) != 256
                    or int(header.group(1)) != int(stats["manifestVersion"]) + 1
                    or stats["origin"] != header.group(2)
                    or stats["publication"] != stats["indexPublication"]
                    or int(stats["manifestVersion"]) != int(stats["indexVersion"]) + 2
                    or revisions[0] != "PCR2|" + stats["origin"] + "|" + stats["manifestVersion"]):
                raise ValueError("Full physical Home gate requires the protected manifest and its actual partition revisions")

        if "simultaneousPoisonedPartitions" in poison_source.read_text():
            scenarios.append("multiple")
        if "expiredWholeNodeExits" in poison_source.read_text():
            scenarios.append("node-lease-expiry")
        if "closedPhysicalVoterCannotPublishRecovery" in poison_source.read_text():
            scenarios.append("graceful-shutdown")
        if "foreignPoisonNoticeCannotStarveAnotherPhysicalPartitionRecovery" in poison_source.read_text():
            scenarios.append("blocked-poison-notice")
            recovered = BLOCKED_NOTICE_ACK.findall(log)
            if len(recovered) != 1 or set(recovered[0]) != {"P000", "P001"}:
                raise ValueError("Common blocked poison notice did not preserve independent physical recovery")
        if "bothColdVotersRecoverUnsignedStrictTailsWithoutReplayingThem" in poison_source.read_text():
            scenarios.append("cold-strict-tails")
            if len(COLD_TAIL_ACK.findall(log)) != 1:
                raise ValueError("Common cold strict tail recovery lacks genuine Home business ACK evidence")
        if "mixedColdOriginalReplicaRetainsItsLastQuorumCertificate" in poison_source.read_text():
            scenarios.append("cold-original-replica-ahead")
            for marker in ("T554_MIXED_COLD_ORIGINAL_E2_REPLICA_AHEAD_QUORUM_HOME_PASS",
                           "T554_BOTH_COLD_REPLICA_AHEAD_SIGNED_PREFIX_HOME_AND_BUSINESS_ACK_PASS"):
                if len(re.findall(r"^[.]*" + marker + "$", log, re.M)) != 1:
                    raise ValueError("Missing physical recovery proof for the replica-ahead case")
        if "bothColdVotersKeepAnUncertifiedSixtyFourCommandGroupOutsideReplay" in poison_source.read_text():
            scenarios.append("cold-strict-batch-tails")
            if len(COLD_BATCH_TAIL_ACK.findall(log)) != 1:
                raise ValueError("Common 64-command cold tail recovery lacks its complete physical proof")
        if "normalDualAsyncBackupOutageRetainsLocallyAcknowledgedWrites" in poison_source.read_text():
            scenarios.append("normal-dual-async")
            if len(NORMAL_ASYNC_ACK.findall(log)) != 1:
                raise ValueError("Common normal async physical ACK and prefix recovery evidence is incomplete")
        if "normalDualAsyncSixtyFourLocalAcksCatchUpOnTheOriginalPhysicalVoters" in poison_source.read_text():
            scenarios.append("normal-dual-async-pipeline-64")
            if len(NORMAL_ASYNC_PIPELINE.findall(log)) != 1:
                raise ValueError("Common bounded async pipeline lacks its real physical catchup proof")
        if "normalDualAsyncPrimaryKilledAfterLocalAckReturnsThroughRealWitnessedRecovery" in poison_source.read_text():
            scenarios.append("normal-dual-async-primary-kill")
            cumulative_marker = '" originalLocalHead=2 originalPrimaryWalUnchanged=true"' in poison_source.read_text()
            expected_kill_marker = NORMAL_ASYNC_KILL_CUMULATIVE if cumulative_marker else NORMAL_ASYNC_KILL
            if len(expected_kill_marker.findall(log)) != 1:
                raise ValueError("Common normal async primary SIGKILL and witnessed Home proof is incomplete")
        if "normalDualAsyncFullQueuePrimaryKilledReturnsOnlyTheAuthenticatedBackupPrefix" in poison_source.read_text():
            scenarios.append("normal-dual-async-pipeline-64-primary-kill")
            markers = NORMAL_ASYNC_PIPELINE_KILL.findall(log)
            if len(markers) != 1 or not 1 <= int(markers[0]) <= 65:
                raise ValueError("Common full async queue primary crash proof is incomplete")
        grouped_scenario = "normal-dual-async-pipeline-64-grouped-primary-kill"
        if "eightLocalGroupsPrimaryKilledReturnsOnlyTheAuthenticatedBackupPrefix" in poison_source.read_text():
            scenarios.append(grouped_scenario)
        if "normalDualAsyncBackupNodeExpiryPreservesLocalAckAndContinuesWriting" in poison_source.read_text():
            scenarios.append("normal-dual-async-backup-expiry")
            required_proof = NORMAL_ASYNC_MIXED_STRICT_TAIL if mixed_strict_tail else NORMAL_ASYNC_BACKUP_EXPIRY
            if len(required_proof.findall(log)) != 1:
                raise ValueError("Common normal async surviving owner did not retain its local committed suffix")
        if "busyStrictWalRotatesAndReturnsHomeWithoutAStoppedVoter" in poison_source.read_text():
            scenarios.append("planned-wal-rotation")
            for marker in ("T554_AUTOMATIC_STRICT_RAW_RECLAIM_BOTH_AUTHENTICATED_HISTORIES_PRESERVED_PASS",
                           "T554_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK_PASS",
                           "T554_AUTOMATIC_STRICT_WAL_ROTATION_WITH_LIVE_VOTERS_PASS"):
                if len(re.findall(r"^[.]*" + marker + "$", log, re.M)) != 1:
                    raise ValueError("Automatic WAL rotation/reclaim lacks its genuine physical restart proof")
            concurrent_read = "a-concurrent-retired-archive-read-proof" in poison_source.read_text()
            if concurrent_read and len(re.findall(r"^[.]*T554_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM_PASS$", log, re.M)) != 1:
                raise ValueError("Automatic WAL reclaim lacks actual concurrent registry read proof")
            wal_reclaim = verify_automatic_wal_reclaim(evidence_root / "planned-wal-rotation", concurrent_read)
        if "retiredWalCompactsOnBothVotersWhenOnlyOneInitiatesRotation" in poison_source.read_text():
            scenarios.append("one-sided-wal-rotation")
            for marker in ("T554_ONE_SIDED_AUTOMATIC_STRICT_RAW_RECLAIM_BOTH_AUTHENTICATED_HISTORIES_PRESERVED_PASS",
                           "T554_ONE_SIDED_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK_PASS",
                           "T554_ONE_SIDED_AUTOMATIC_STRICT_WAL_ROTATION_WITH_LIVE_VOTERS_PASS"):
                if len(re.findall(r"^[.]*" + marker + "$", log, re.M)) != 1:
                    raise ValueError("One-sided WAL rotation lacks both voters' reclaim and cold replay proof")
            directory = evidence_root / "one-sided-wal-rotation"
            if concurrent_read and len(re.findall(r"^[.]*T554_ONE_SIDED_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM_PASS$", log, re.M)) != 1:
                raise ValueError("One-sided WAL reclaim lacks actual concurrent registry read proof")
            reclaimed = verify_one_sided_wal_reclaim(directory, concurrent_read)
            if wal_reclaim is None:
                raise ValueError("One-sided WAL rotation cannot replace the original physical rotation gate")
            wal_reclaim['one_sided_rotation'] = reclaimed
        if "retiredWalCompactsAcrossSuccessiveRotationsWithoutLosingOlderHistory" in poison_source.read_text():
            scenarios.append("successive-wal-rotations")
            for marker in ("T554_SUCCESSIVE_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM_PASS",
                           "T554_SUCCESSIVE_BOTH_STRICT_PREFIXES_RECLAIMED_WITH_ORIGINAL_HISTORY_READ_PASS",
                           "T554_SUCCESSIVE_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK_PASS",
                           "T554_SUCCESSIVE_AUTOMATIC_STRICT_WAL_ROTATION_WITH_LIVE_VOTERS_PASS"):
                if len(re.findall(r"^[.]*" + marker + "$", log, re.M)) != 1:
                    raise ValueError("Successive WAL reclaim lacks its complete physical cold-replay proof")
            if wal_reclaim is None:
                raise ValueError("Successive WAL reclaim cannot replace the original rotation gate")
            wal_reclaim['successive_rotations'] = verify_successive_wal_reclaim(evidence_root / "successive-wal-rotations")
        if "retiredCumulativeIndexRebasesWithLiveVotersAndColdReplay" in poison_source.read_text():
            scenarios.append("retired-index-compaction")
            delayed_probe = "rotationBusinessProbeUsesAcknowledgedImageAfterOriginalWalReclaim" in poison_source.read_text()
            for marker in ("T554_RETIRED_CUMULATIVE_INDEX_BOTH_ORIGINAL_HEAD_VOTES_REBASED_PASS",
                           "T554_RETIRED_INDEX_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM_PASS",
                           "T554_RETIRED_INDEX_AUTOMATIC_STRICT_RAW_RECLAIM_BOTH_AUTHENTICATED_HISTORIES_PRESERVED_PASS",
                           "T554_RETIRED_INDEX_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK_PASS",
                           "T554_RETIRED_INDEX_AUTOMATIC_STRICT_WAL_ROTATION_WITH_LIVE_VOTERS_PASS"):
                if len(re.findall(r"^[.]*" + marker + "$", log, re.M)) != (2 if delayed_probe else 1):
                    raise ValueError("Retired cumulative index lacks original votes, archive reads or cold strict commits")
            if wal_reclaim is None:
                raise ValueError("Retired index compaction cannot replace the original WAL rotation gate")
            wal_reclaim['retired_commit_index'] = verify_retired_index_compaction(evidence_root / "retired-index-compaction")
            if delayed_probe:
                scenarios.append("delayed-rotation-business-probe")
                wal_reclaim['delayed_business_probe'] = verify_retired_index_compaction(
                    evidence_root / "delayed-rotation-business-probe")
        if "asymmetricSegmentBoundariesPreserveQuorumUntilAuditRolloverAndColdRestart" in poison_source.read_text():
            scenarios.append("segmented-wal")
            for marker in ("T554_SEGMENTED_E2_UNCHANGED_AFTER_MAINTENANCE_ACKS_80_A40_B80_PASS",
                           "T554_SEGMENTED_INDEX_ORIGINAL_HEAD_VOTES_REBASED_PASS",
                           "T554_SEGMENTED_INDEX_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM_PASS",
                           "T554_SEGMENTED_INDEX_AUTOMATIC_STRICT_RAW_RECLAIM_BOTH_AUTHENTICATED_HISTORIES_PRESERVED_PASS",
                           "T554_SEGMENTED_INDEX_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK_PASS"):
                if len(re.findall(r"^[.]*" + marker + "$", log, re.M)) != 1:
                    raise ValueError("Same-Epoch segments lack verified physical replay or reclaim")
            wal_reclaim["same_epoch_segments"] = verify_retired_index_compaction(
                evidence_root / "segmented-wal", segmented=True)
            if "T554_SEGMENTED_INTERRUPTED_UNLINK_AUTOMATIC_RESUME_PASS" in poison_source.read_text():
                wal_reclaim["same_epoch_segments"]["resumed_interrupted_unlink"] = verify_interrupted_wal_reclaim(log)
        if "expiredStrictArchivesRequireConsumersAndBothInstalledCheckpointsBeforeColdRestart" in poison_source.read_text():
            scenarios.append("expire-archives")
            wal_reclaim["archive_expiry"] = verify_archive_expiry(evidence_root / "expire-archives", log)
        for scenario in scenarios:
            directory = evidence_root / scenario
            for required in ("DemoSvrA.log", "DemoSvrB.log", "final-manifest.txt"):
                if not (directory / required).is_file():
                    raise ValueError("Common live poison physical process evidence is missing")
            if ('require-final-actual-roles' in poison_source.read_text()
                    and scenario in {"node-lease-expiry", "graceful-shutdown"}):
                verify_live_role_census(directory)
            if scenario == "node-lease-expiry":
                events = (directory / "supervisor-events.txt").read_text().splitlines()
                original = (directory / "DemoSvrB.attempt-0.log").read_text()
                if (not events or events[0] != "attempt=0 exit=78"
                        or "FATAL_COMMON_NODE_EPOCH_FENCED exiting JVM (78)" not in original):
                    raise ValueError("Common expired node did not exit through the physical process lifecycle")
            if scenario == "cold-original-replica-ahead":
                for side in ("a", "b"):
                    for proof in ("original-tail-home-ack", "cold-home-business-proof"):
                        if not (directory / f"{side}-{proof}").is_file():
                            raise ValueError("Missing physical voter evidence for replica-ahead recovery")
            if scenario == "cold-strict-tails" and UNEQUAL_RETIRED in poison_source.read_text():
                verify_unequal_retired_tails(directory, log)
                unequal_retained = True
            if scenario == "cold-strict-batch-tails":
                verify_cold_batch_prefixes(directory)
            if scenario == "graceful-shutdown":
                events = (directory / "supervisor-events.txt").read_text().splitlines()
                if not events or events[0] != "attempt=0 exit=143":
                    raise ValueError("Common graceful shutdown did not retain its original physical exit")
                if "LOCAL_DURABLE_ASYNC" not in (directory / "r-first-ack.txt").read_text():
                    raise ValueError("Common survivor did not continue durably before graceful voter return")
                if 'intermediate-strict-write' in poison_source.read_text():
                    marker = 'T554_NONZERO_STRICT_REARM_HOME_ORIGINAL_QUORUM_ACK_REPLAY_PASS'
                    if len(re.findall(r'^[.]*' + marker + '$', log, re.M)) != 1:
                        raise ValueError('Missing nonempty strict predecessor Home replay gate')
                    verify_nonempty_strict_home_predecessor(directory,
                        require_local_predecessor='a-intermediate-local-ack' in poison_source.read_text())
            if scenario.startswith("normal-dual-async"):
                receipt = (directory / "a-local-acked-before-peer").read_text().strip()
                expected_head = 65 if scenario.startswith("normal-dual-async-pipeline-64") else 2
                if receipt != f"LOCAL_DURABLE_ASYNC P000 2 {expected_head} rpoRisk=true":
                    raise ValueError("Common normal async original LOCAL receipt is missing")
                if '"a-local-history-read-before-peer"' in poison_source.read_text():
                    accepted = (directory / 'a-local-history-read-before-peer').read_text().strip()
                    if accepted != (f'LOCAL_ACCEPTED P000 2 {expected_head} frames={expected_head} '
                                    'originalSignedHead=true'):
                        raise ValueError('Common normal async accepted history was not authenticated before peer return')
                if scenario == "normal-dual-async-pipeline-64":
                    verify_async_pipeline_prefixes(directory)
                if (scenario.endswith("primary-kill")
                        and not (directory / "DemoSvrA.attempt-0.log").is_file()):
                    raise ValueError("Common normal async killed primary log is missing")
                if scenario == grouped_scenario:
                    verify_grouped_async_primary_crash(directory, log)
                elif scenario == "normal-dual-async-pipeline-64-primary-kill":
                    verify_async_pipeline_primary_prefixes(directory)
                elif scenario.endswith("primary-kill"):
                    if cumulative_marker and not (directory / "authenticated-fixture-frontier-P000-2.txt").is_file():
                        raise ValueError("Common cumulative async recovery lacks its actual authenticated frontier")
                    verify_normal_async_primary_prefixes(directory)
                if (directory / "client-ack-policy.txt").read_text().strip() != "LOCAL_DURABLE_ASYNC version=0":
                    raise ValueError("Common normal async immutable client ACK pin is missing")
            if scenario == "normal-dual-async-backup-expiry":
                markers = ["a-async-survivor-preserved", "a-async-survivor-home-proof"]
                if mixed_strict_tail:
                    markers.extend(["a-async-strict-tail-failed", "a-async-strict-tail-home-proof"])
                for marker in markers:
                    if not (directory / marker).is_file():
                        raise ValueError("Common normal async surviving owner and rejoin proofs are missing")
                events = (directory / "supervisor-events.txt").read_text().splitlines()
                if not events or events[0] != "attempt=0 exit=78":
                    raise ValueError("Common normal async backup did not expire through its real node fence")
            poison_evidence[scenario] = evidence_hashes(directory)
    recovery_evidence = {}
    full_source = result / "source/src/test/java/com/app/common/replication/CommonCertifiedFirstReadyE2AutomaticRecoveryTest.java"
    if '"voter-states-before-cleanup.txt"' in full_source.read_text():
        directory = result / "process-evidence"
        for name in ("home", "keys", "birth", "data-a", "data-b", "c"):
            if not (directory / name).is_dir():
                raise ValueError("Common full recovery physical files are missing")
        if not (directory / "final-manifest.txt").is_file():
            raise ValueError("Common full recovery final manifest is missing")
        states = (directory / "voter-states-before-cleanup.txt").read_text().splitlines()
        expected = {"second-return-a": "alive", "return-b": "alive", "return-a": "exit=137",
                    "original-b": "exit=137", "original-a": "exit=137", "witness": "alive"}
        if len(states) != len(expected) or dict(line.split(" ", 1) for line in states) != expected:
            raise ValueError("Common full recovery voters did not retain the expected physical lifecycles")
        recovery_evidence = evidence_hashes(directory)
    interrupted = lines.count(INTERRUPTED) == 1 and log.find(INTERRUPTED) < both[0].start()
    if os.environ.get("MAC_DEMO_REQUIRE_INTERRUPTED_RETURN") == "true" and not interrupted:
        raise ValueError("Common physical test is missing the interrupted signed Stage recovery")
    overlap_evidence = {}
    if interrupted and "T554_READ_ONLY_RETURN_WITNESSED_LOSS_AND_256_HOME_PASS" in full_source.read_text():
        matches = re.findall(r"^T554_READ_ONLY_RETURN_WITNESSED_LOSS_AND_256_HOME_PASS held=(P[0-9]{3}) "
                             r"interrupted=P000 equalWal=256 equalSnapshot=256$", log, re.M)
        directory = result / "process-evidence-interrupted"
        if len(matches) != 1 or matches[0] == "P000":
            raise ValueError("Missing physical overlap of two distinct signed recovery stages")
        before = (directory / "admitted-return-manifest.txt").read_text().splitlines()
        after = (directory / "final-manifest.txt").read_text().splitlines()
        waiting = (directory / "return-a.log").read_text()
        if ("COMMON_RETURN_WAITING_WITHOUT_WRITE_LEASE node=DemoSvrA" not in waiting
                or "P000|4|DemoSvrB|DemoSvrA|STRICT_QUORUM|RECOVERING" not in before
                or len(before) != 257 or len(after) != 257
                or not any(row.startswith(matches[0] + "|") and row.endswith("|LOCAL_DURABLE_ASYNC|READY")
                           for row in before[1:])):
            raise ValueError("Interrupted return lacks the held P000 and completed witnessed loss")
        for number, (source, target) in enumerate(zip(sorted(before[1:]), sorted(after[1:]))):
            partition, epoch, primary, replica, policy, state = source.split("|")
            home, buddy = ("DemoSvrA", "DemoSvrB") if number < 128 else ("DemoSvrB", "DemoSvrA")
            expected = int(epoch) + int(policy == "LOCAL_DURABLE_ASYNC") + int(primary != home)
            if partition != f"P{number:03d}" or target != f"{partition}|{expected}|{home}|{buddy}|STRICT_QUORUM|READY":
                raise ValueError("Interrupted partition failed its exact individual Home transition")
        overlap_evidence = evidence_hashes(directory)
    cumulative_model = None
    if (result / "source/src/main/java/com/app/common/replication/DurableWalCumulativeCommitProtocol.java").is_file():
        cumulative_model = verify_cumulative_runtime_evidence(result / "process-evidence")
    seal = {"common_revision": revision, "common_sha256": digest,
            "fixture_revision": identity_lines[2].split("=", 1)[1],
            "transcript_sha256": hashlib.sha256(log_bytes).hexdigest(),
            "equal_wal_pairs_per_verification": 256, "equal_snapshot_pairs_per_verification": 256,
            "protected_partition_recovery": "held-signed-stage" in poison_evidence,
            "both_directions_and_repeated_home": True, "interrupted_local_rearm": interrupted,
            "normal_dual_async": {"normal-dual-async", "normal-dual-async-primary-kill",
                                  "normal-dual-async-backup-expiry"}.issubset(poison_evidence),
            "normal_dual_async_max_pending_per_partition": 64 if "normal-dual-async-pipeline-64" in poison_evidence else 1,
            "normal_dual_async_pipeline_physical_proof": "normal-dual-async-pipeline-64" in poison_evidence,
            "normal_dual_async_grouped_primary_crash": "normal-dual-async-pipeline-64-grouped-primary-kill" in poison_evidence,
            "normal_dual_async_full_queue_primary_crash": "normal-dual-async-pipeline-64-primary-kill" in poison_evidence,
            "normal_dual_async_current_local_history": bool(poison_evidence)
                and '"a-local-history-read-before-peer"' in poison_source.read_text(),
            "normal_dual_async_recovery_head": "backup_certified_committed",
            "automatic_wal_rotation_and_raw_reclaim": wal_reclaim,
            "unequal_raw_tail_preserved_outside_commit_indexes": unequal_retained,
            "live_poison_recovery_evidence": poison_evidence,
            "full_recovery_physical_evidence": recovery_evidence,
            "read_only_rejoin_physical_evidence": overlap_evidence,
            "actual_cumulative_runtime_evidence": cumulative_model}
    if (result / "status").read_text().strip() not in {"NO_GO", "PASS"}:
        raise ValueError("Unexpected initial Common verification status")
    temporary = result / "seal.tmp"
    temporary.write_text(json.dumps(seal, indent=2, sort_keys=True) + "\n")
    temporary.replace(result / "verification.seal.json")
    temporary = result / "status.tmp"
    temporary.write_text("PASS\n")
    temporary.replace(result / "status")
    print(f"Common physical result verified: {result}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))

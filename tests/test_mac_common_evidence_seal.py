import hashlib
from pathlib import Path
import runpy
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib


SEAL = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/finalize-mac-common-failover.py'))


class PhysicalEvidenceSealTest(unittest.TestCase):
    def test_interrupted_reclaim_requires_one_retry_before_cold_restart(self):
        verify = SEAL['verify_interrupted_wal_reclaim']
        read = "T554_SEGMENTED_INDEX_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM_PASS"
        retry = "T554_SEGMENTED_INTERRUPTED_UNLINK_AUTOMATIC_RESUME_PASS"
        cold = "T554_SEGMENTED_INDEX_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK_PASS"
        self.assertTrue(verify("\n".join([read, "." + retry, cold])))
        for events in ([read, cold], [read, retry, retry, cold], [read, cold, retry],
                       [read, "not verified " + retry, cold], [read, retry]):
            with self.assertRaises(ValueError):
                verify("\n".join(events))

    def test_asymmetric_restart_requires_contiguous_bytes_and_no_retired_suffix(self):
        load = SEAL['read_restarted_wal']
        with tempfile.TemporaryDirectory() as temp:
            old, current = Path(temp) / 'epoch-2', Path(temp) / 'epoch-4'
            old.mkdir()
            suffixes = current / 'business.wal.segments'
            suffixes.mkdir(parents=True)
            (current / 'business.wal').write_bytes(b'a' * 31)
            with self.assertRaises(ValueError):
                load(current, old, True, 'b')
            part = suffixes / '31.wal'
            part.write_bytes(b'b' * 31)
            self.assertEqual(load(current, old, True, 'b'), b'a' * 31 + b'b' * 31)
            with self.assertRaises(ValueError):
                load(current, old, True, 'a')
            part.rename(suffixes / '32.wal')
            with self.assertRaises(ValueError):
                load(current, old, True, 'b')
            (suffixes / '32.wal').rename(part)
            (old / 'business.wal.segments').mkdir()
            with self.assertRaises(ValueError):
                load(current, old, False, 'b')

    def test_intermediate_strict_history_must_match_real_wal_and_original_ack(self):
        verify = SEAL['verify_nonempty_strict_home_predecessor']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload = bytes((12, 34, 56))
            raw = struct.pack('>IqqII', 0x43425731, 4, 1, 3,
                              zlib.crc32(struct.pack('>qq', 4, 1) + payload)) + payload
            digest = hashlib.sha256(payload).hexdigest()
            ack = root / 'a-intermediate-strict-ack'
            ack.write_text('epoch=4 quorumDurable=true\nsequence=1\nsha256=' + digest + '\n')
            history = root / 'b-intermediate-strict-history-proof'
            history.write_text('partition=P128 originalEpoch=4 currentEpoch=5\nsequence=1\nsha256='
                               + digest + '\nregistry=actual originalQuorumAck=true replayedBeforeHomeWrite=true\n')
            for side, node in (('a', 'DemoSvrA'), ('b', 'DemoSvrB')):
                old = root / ('data-' + side) / 'DemoSvr' / node / 'P128/epoch-4'
                (old / 'commit-index').mkdir(parents=True)
                (old / 'business.wal').write_bytes(raw)
                (old / 'commit-index/commits.wal').write_bytes(b'checked separately by metadata tests')
            # Isolate the new cross-artifact audit. Existing cumulative-format
            # tests and the physical Java RSA drill remain mandatory.
            with patch.dict(verify.__globals__, cumulative_record_metadata=lambda *a: [(1, hashlib.sha256(raw).hexdigest())]):
                verify(root)
                physical = root / 'data-b/DemoSvr/DemoSvrB/P128/epoch-4/business.wal'
                physical.write_bytes(raw[:-1] + b'x')
                with self.assertRaises(ValueError):
                    verify(root)
                physical.write_bytes(raw)
                history.write_text(history.read_text().replace('currentEpoch=5', 'currentEpoch=4'))
                with self.assertRaises(ValueError):
                    verify(root)

    def test_retired_index_requires_original_votes_full_history_and_cold_commit(self):
        # Byte-format audit only; these dummy signatures cannot qualify P0.
        import gzip
        def utf(value):
            raw = value.encode('ascii')
            return struct.pack('>H', len(raw)) + raw
        def wal(epoch, count):
            payload = bytes((5, 3, 5))
            return b''.join(struct.pack('>IqqII', 0x43425731, epoch, seq, 3,
                zlib.crc32(struct.pack('>qq', epoch, seq) + payload)) + payload
                for seq in range(1, count + 1))
        def index(epoch, raw, count, compact=False, signature=bytes(256)):
            stream, previous, prior_hash = struct.pack('>II', 0x4f544353, 2), 0, 'GENESIS'
            for seq in ([count] if compact else range(1, count + 1)):
                prefix = hashlib.sha256(raw[:31 * seq]).hexdigest()
                votes = [(struct.pack('>I', 2) + utf(node) + utf('P000')
                          + struct.pack('>qq', epoch, seq) + utf(prefix) + utf('a' * 64)
                          + struct.pack('>I', len(signature)) + signature)
                         for node in ('DemoSvrA', 'DemoSvrB')]
                record = (struct.pack('>II', 0x4f544357, 2) + utf('a' * 64)
                          + struct.pack('>qqq', epoch, seq, previous) + utf(prefix)
                          + utf(prior_hash) + struct.pack('>I', 2)
                          + b''.join(struct.pack('>I', len(v)) + v for v in votes))
                stream += struct.pack('>II', len(record), zlib.crc32(record)) + record
                previous, prior_hash = seq, hashlib.sha256(record).hexdigest()
            return stream
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original, current = wal(2, 80), wal(4, 2)
            before, after = index(2, original, 80), index(2, original, 80, True)
            indexes = []
            for side, node in (('a', 'DemoSvrA'), ('b', 'DemoSvrB')):
                base = root / ('data-' + side) / 'DemoSvr' / node / 'P000'
                for epoch, data, commits in ((2, original, after), (4, current, index(4, current, 2))):
                    directory = base / ('epoch-' + str(epoch))
                    (directory / 'commit-index').mkdir(parents=True)
                    path = directory / 'commit-index/commits.wal'
                    path.write_bytes(commits)
                    if epoch == 4:
                        (directory / 'business.wal').write_bytes(data)
                    else:
                        indexes.append(path)
                        archive = directory / 'sealed-wal-history'
                        archive.mkdir()
                        (archive / ('P000-epoch2-seq80-' + hashlib.sha256(original).hexdigest()
                                    + '.wal.gz')).write_bytes(gzip.compress(original))
                captured = root / ('pre-reclaim-' + side + '-index')
                captured.mkdir()
                (captured / 'commits.wal').write_bytes(before)
                (root / ('pre-reclaim-' + side + '.wal')).write_bytes(original)
            (root / 'DemoSvrA.rotation-bytes').write_text('0')
            (root / 'DemoSvrB.rotation-bytes').write_text('2480')
            (root / 'a-concurrent-retired-archive-read-proof').write_text(
                'currentReads=2 archivedReads=1 epoch=2 sequence=1 sha256='
                + hashlib.sha256(original[28:31]).hexdigest()
                + ' rawA=false rawB=false registry=actual\n')
            marker = root / 'retired-index-compaction-proof.txt'
            good = ('epoch=2 head=80 originalA=%d compactA=%d originalB=%d compactB=%d '
                    'originalVotes=true rawA=false rawB=false\n') % (len(before), len(after), len(before), len(after))
            marker.write_text(good)
            result = SEAL['verify_retired_index_compaction'](root)
            self.assertEqual(80, result['original_head'])
            self.assertEqual(len(after), result['a']['compacted_bytes'])
            for bad in (before, index(2, original, 80, True, b'x' * 256), after[:-1]):
                indexes[1].write_bytes(bad)
                with self.assertRaises(ValueError):
                    SEAL['verify_retired_index_compaction'](root)
            indexes[1].write_bytes(after)
            marker.write_text(good.replace('originalVotes=true', 'originalVotes=false'))
            with self.assertRaises(ValueError):
                SEAL['verify_retired_index_compaction'](root)

            marker.write_text(good)
            log = "\n".join("T554_" + name + "_PASS" for name in (
                "EXPIRY_INDEX_REBASED", "EXPIRE_ACTUAL_REGISTRY_READ_DURING_WAL_RECLAIM",
                "EXPIRE_AUTOMATIC_STRICT_RAW_RECLAIM_BOTH_AUTHENTICATED_HISTORIES_PRESERVED",
                "EXPIRE_LAGGING_CONSUMER_BLOCKS_THEN_DUAL_ARCHIVE_EXPIRY",
                "EXPIRE_COMPACTED_HISTORY_BOTH_PHYSICAL_VOTERS_RESTART_REPLAY_AND_NEW_QUORUM_ACK"))
            verify = SEAL['verify_archive_expiry']
            for side in ("a", "b"):
                node = "DemoSvr" + side.upper()
                (root / (side + "-consumer-behind")).touch()
                (root / (side + "-compact-cold-proof")).touch()
                voter_log = root / (node + ".before-expiry-restart.log")
                voter_log.write_text(f"COMMON_RETIRED_STRICT_ARCHIVE_EXPIRED service=DemoSvr node={node} partition=P000 bytes=677\n")
            (root / 'consumer-e4').write_text("4")
            copies = list(root.rglob("*.wal.gz"))
            self.assertEqual(2, len(copies))
            for copy in copies:
                with self.assertRaises(ValueError):
                    verify(root, log)
                copy.unlink()
            self.assertEqual(2, verify(root, log)["expired_copies"])
            with self.assertRaises(ValueError):
                SEAL['verify_retired_index_compaction'](root)
            for broken in (log.split("\n", 1)[1], log + "\n" + log, "\n".join(reversed(log.splitlines()))):
                with self.assertRaises(ValueError):
                    verify(root, broken)
            (root / 'consumer-e4').write_text("2")
            with self.assertRaises(ValueError):
                verify(root, log)
            (root / 'consumer-e4').write_text("4")
            voter_log.write_text("")
            with self.assertRaises(ValueError):
                verify(root, log)

    def test_native_test_count_includes_inline_and_parameterized_annotations(self):
        source = "@Test\npublic void first() {}\n    @Test public void second() {}\n@Test(timeout=1) public void third() {}\n// @Test ignored comment\n"
        self.assertEqual(3, SEAL['declared_junit_tests'](source))

    def test_automatic_reclaim_keeps_both_certified_histories_and_new_commit_after_restart(self):
        # Format audit only: dummy signatures cannot qualify real P0.
        import gzip
        def utf(value):
            raw=value.encode('ascii');return struct.pack('>H',len(raw))+raw
        def wal(epoch,count):
            return b''.join(struct.pack('>IqqII',0x43425731,epoch,seq,3,
                zlib.crc32(struct.pack('>qq',epoch,seq)+b'abc'))+b'abc' for seq in range(1,count+1))
        def index(epoch,count,raw):
            prefix=hashlib.sha256(raw).hexdigest();votes=[]
            for node in ('DemoSvrA','DemoSvrB'):
                votes.append(struct.pack('>I',2)+utf(node)+utf('P000')+struct.pack('>qq',epoch,count)
                    +utf(prefix)+utf('a'*64)+struct.pack('>I',256)+bytes(256))
            body=(struct.pack('>II',0x4f544357,2)+utf('a'*64)+struct.pack('>qqq',epoch,count,0)
                +utf(prefix)+utf('GENESIS')+struct.pack('>I',2)
                +b''.join(struct.pack('>I',len(v))+v for v in votes))
            return struct.pack('>II',0x4f544353,2)+struct.pack('>II',len(body),zlib.crc32(body))+body
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);original=wal(2,1);current=wal(4,2);sides=[]
            for side,node in [('a','DemoSvrA'),('b','DemoSvrB')]:
                base=root/('data-'+side)/'DemoSvr'/node/'P000';sides.append(base)
                for epoch,raw,count in [(2,original,1),(4,current,2)]:
                    directory=base/('epoch-'+str(epoch));(directory/'commit-index').mkdir(parents=True)
                    (directory/'commit-index/commits.wal').write_bytes(index(epoch,count,raw))
                    if epoch==4:(directory/'business.wal').write_bytes(raw)
                archive=base/'epoch-2/sealed-wal-history';archive.mkdir()
                name='P000-epoch2-seq1-'+hashlib.sha256(original).hexdigest()+'.wal.gz'
                (archive/name).write_bytes(gzip.compress(original))
            self.assertEqual(2,SEAL['verify_automatic_wal_reclaim'](root)['cold_restart_committed_head'])
            (root/'DemoSvrA.rotation-bytes').write_text('0')
            (root/'DemoSvrB.rotation-bytes').write_text('31')
            self.assertEqual(2,SEAL['verify_one_sided_wal_reclaim'](root)['cold_restart_committed_head'])
            for node,bad in [('DemoSvrA','31'),('DemoSvrB','0')]:
                marker=root/(node+'.rotation-bytes');prior=marker.read_text();marker.write_text(bad)
                with self.assertRaises(ValueError):SEAL['verify_one_sided_wal_reclaim'](root)
                marker.write_text(prior)
            concurrent=root/'a-concurrent-retired-archive-read-proof'
            good=('currentReads=2 archivedReads=1 epoch=2 sequence=1 sha256='
                  +hashlib.sha256(original[28:]).hexdigest()+' rawA=false rawB=false registry=actual\n')
            concurrent.write_text(good)
            self.assertEqual({'current':2,'archived':1},SEAL['verify_one_sided_wal_reclaim'](root,True)['concurrent_registry_reads'])
            for bad in (good.replace('currentReads=2','currentReads=1'),
                        good.replace('archivedReads=1','archivedReads=0'),
                        good.replace('registry=actual','registry=copied'),
                        good.replace(hashlib.sha256(original[28:]).hexdigest(),'0'*64)):
                concurrent.write_text(bad)
                with self.assertRaises(ValueError):SEAL['verify_one_sided_wal_reclaim'](root,True)
            concurrent.write_text(good)
            (sides[1]/'epoch-2/business.wal').write_bytes(original)
            with self.assertRaises(ValueError):SEAL['verify_automatic_wal_reclaim'](root)
            (sides[1]/'epoch-2/business.wal').unlink()
            (sides[1]/'epoch-4/business.wal').write_bytes(current[:-1])
            with self.assertRaises(ValueError):SEAL['verify_automatic_wal_reclaim'](root)
            (sides[1]/'epoch-4/business.wal').write_bytes(current)
            target=next((sides[1]/'epoch-2/sealed-wal-history').glob('*.gz'))
            target.write_bytes(gzip.compress(original+b'corrupt'))
            with self.assertRaises(ValueError):SEAL['verify_automatic_wal_reclaim'](root)

            # Two reclaimed epochs and a new strict commit after E6 restart.
            for base in sides:
                for epoch in (2, 4, 6):
                    raw=wal(epoch,1);directory=base/('epoch-'+str(epoch))
                    (directory/'commit-index').mkdir(parents=True,exist_ok=True)
                    (directory/'commit-index/commits.wal').write_bytes(index(epoch,1,raw))
                    if epoch==6:(directory/'business.wal').write_bytes(raw)
                    else:
                        (directory/'business.wal').unlink(missing_ok=True)
                        archive=directory/'sealed-wal-history';archive.mkdir(exist_ok=True)
                        (archive/('P000-epoch'+str(epoch)+'-seq1-'+hashlib.sha256(raw).hexdigest()+'.wal.gz')).write_bytes(gzip.compress(raw))
            successive=root/'a-successive-archive-read-proof'
            successive.write_text('epochs=2,4 heads=1,1 currentEpoch=6 rawA=false rawB=false registry=actual\n')
            self.assertEqual(4,SEAL['verify_successive_wal_reclaim'](root)['second']['original_epoch'])
            (sides[1]/'epoch-4/business.wal').write_bytes(wal(4,1))
            with self.assertRaises(ValueError):SEAL['verify_successive_wal_reclaim'](root)
            (sides[1]/'epoch-4/business.wal').unlink()
            second=next((sides[1]/'epoch-4/sealed-wal-history').glob('*.gz'));saved=second.read_bytes();second.unlink()
            with self.assertRaises(ValueError):SEAL['verify_successive_wal_reclaim'](root)
            second.write_bytes(saved);successive.write_text(successive.read_text().replace('currentEpoch=6','currentEpoch=4'))
            with self.assertRaises(ValueError):SEAL['verify_successive_wal_reclaim'](root)

    @staticmethod
    def pipeline_records(partition, heads):
        # Synthetic format audit only. Dummy signatures do not authorize any
        # commit, customer ACK or real P0 result.
        def utf(value):
            raw = value.encode('ascii')
            return struct.pack('>H', len(raw)) + raw
        frames = []
        for seq in range(1, 66):
            payload = bytes((5, 3, 5)) if seq == 1 else bytes((99, 98, 97))
            frames.append(struct.pack('>IqqII', 0x43425731, 2, seq, len(payload),
                                      zlib.crc32(struct.pack('>qq', 2, seq) + payload)) + payload)
        previous, prior_hash = 0, 'GENESIS'
        stream = struct.pack('>II', 0x4f544353, 2)
        for seq in heads:
            prefix = hashlib.sha256(b''.join(frames[:seq])).hexdigest()
            votes = []
            for node in ('DemoSvrA', 'DemoSvrB'):
                votes.append(struct.pack('>I', 2) + utf(node) + utf(partition) + struct.pack('>qq', 2, seq)
                             + utf(prefix) + utf('a' * 64) + struct.pack('>I', 256) + bytes(256))
            body = (struct.pack('>II', 0x4f544357, 2) + utf('a' * 64) + struct.pack('>qqq', 2, seq, previous)
                    + utf(prefix) + utf(prior_hash) + struct.pack('>I', 2)
                    + b''.join(struct.pack('>I', len(vote)) + vote for vote in votes))
            stream += struct.pack('>II', len(body), zlib.crc32(body)) + body
            previous, prior_hash = seq, hashlib.sha256(body).hexdigest()
        return frames, stream

    def test_unequal_raw_tail_must_survive_outside_both_indexes(self):
        verify = SEAL['verify_unequal_retired_tails']
        marker = SEAL['UNEQUAL_RETIRED']
        frames, stream = self.pipeline_records('P003', (1,))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for side, node, count in [('a', 'DemoSvrA', 2), ('b', 'DemoSvrB', 1)]:
                epoch = root / ('data-' + side) / 'DemoSvr' / node / 'P003/epoch-2'
                (epoch / 'commit-index').mkdir(parents=True)
                (epoch / 'business.wal').write_bytes(b''.join(frames[:count]))
                (epoch / 'commit-index/commits.wal').write_bytes(stream)
            verify(root, marker)
            for wrong in ('', marker + '\n' + marker, 'not verified ' + marker):
                with self.assertRaises(ValueError):
                    verify(root, wrong)
            a = root / 'data-a/DemoSvr/DemoSvrA/P003/epoch-2'
            (a / 'business.wal').write_bytes(frames[0])
            with self.assertRaises(ValueError):
                verify(root, marker)
            (a / 'business.wal').write_bytes(b''.join(frames[:2]))
            (a / 'commit-index/commits.wal').write_bytes(self.pipeline_records('P003', (1, 2))[1])
            with self.assertRaises(ValueError):
                verify(root, marker)

    def test_async_pipeline_checks_original_65_frames_and_both_cumulative_copies(self):
        frames, stream = self.pipeline_records('P000', (1, 65))
        wal = b''.join(frames)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = []
            for side, node in (('a', 'DemoSvrA'), ('b', 'DemoSvrB')):
                epoch = root / ('data-' + side) / 'DemoSvr' / node / 'P000/epoch-2'
                (epoch / 'commit-index').mkdir(parents=True)
                (epoch / 'business.wal').write_bytes(wal)
                (epoch / 'commit-index/commits.wal').write_bytes(stream)
                paths.append(epoch)
            SEAL['verify_async_pipeline_prefixes'](root)
            for bad in (wal[:-1], wal + frames[-1], bytes((wal[0] ^ 1,)) + wal[1:]):
                (paths[1] / 'business.wal').write_bytes(bad)
                with self.subTest(bytes=len(bad)), self.assertRaises(ValueError):
                    SEAL['verify_async_pipeline_prefixes'](root)
            (paths[1] / 'business.wal').write_bytes(wal)
            (paths[1] / 'commit-index/commits.wal').write_bytes(struct.pack('>II', 0x4f544353, 2))
            with self.assertRaises(ValueError):
                SEAL['verify_async_pipeline_prefixes'](root)
            # Full-queue crash audit accepts the actual retained frontier,
            # including legal late delivery, and rejects a claimed longer head.
            first_end = 16 + struct.unpack_from('>I', stream, 8)[0]
            first_stream = stream[:first_end]
            (paths[0] / 'commit-index/commits.wal').write_bytes(first_stream)
            (root / 'a-original-local-acked.wal').write_bytes(wal)
            (root / 'b-original-committed-prefix.wal').write_bytes(frames[0])
            (root / 'a-home-business-proof').touch()
            (root / 'a-local-acked-before-peer').write_text('LOCAL_DURABLE_ASYNC P000 2 65 rpoRisk=true\n')
            for head, committed in ((1, first_stream), (65, stream)):
                raw = b''.join(frames[:head])
                (paths[1] / 'business.wal').write_bytes(raw)
                (paths[1] / 'commit-index/commits.wal').write_bytes(committed)
                frontier = root / 'authenticated-fixture-frontier-P000-2.txt'
                frontier.write_text('head=' + str(head) + ' sha256=' + hashlib.sha256(raw).hexdigest() + '\n')
                SEAL['verify_async_pipeline_primary_prefixes'](root)
                grouped = SEAL['verify_grouped_async_primary_crash']
                marker = ('T554_NORMAL_DUAL_ASYNC_GROUPS_8X8_PRIMARY_SIGKILL_REAL_WITNESS_HOME_PASS '
                          f'backupCommittedHead={head} originalLocalHead=65 originalPrimaryWalUnchanged=true '
                          'backupCommittedPrefixUnchanged=true uncommittedTailExcluded=true home128Each=true\n')
                boundaries = root / 'a-grouped-local-heads'
                boundaries.write_text('9\n17\n25\n33\n41\n49\n57\n65\n')
                grouped(root, marker)
                for invalid in ('', marker * 2, marker.replace('GROUPS_8X8', '64'),
                                marker.replace(f'Head={head} ', 'Head=17 ', 1),
                                marker.replace(f'Head={head} ', 'Head=2 ', 1)):
                    with self.assertRaises(ValueError):
                        grouped(root, invalid)
                boundaries.write_text('9\n17\n25\n33\n49\n57\n65\n')
                with self.assertRaises(ValueError):
                    grouped(root, marker)
                frontier.write_text('head=66 sha256=' + hashlib.sha256(raw).hexdigest() + '\n')
                with self.assertRaises(ValueError):
                    SEAL['verify_async_pipeline_primary_prefixes'](root)
                frontier.write_text('head=' + str(head) + ' sha256=' + hashlib.sha256(raw).hexdigest() + '\n')
                (paths[1] / 'business.wal').write_bytes(raw[:-1])
                with self.assertRaises(ValueError):
                    SEAL['verify_async_pipeline_primary_prefixes'](root)

    def test_actual_cumulative_model_rejects_legacy_or_mismatched_vote_metadata(self):
        # Format/chain checks only; dummy signatures never supply RSA authority.
        member, prefix, nodes = 'a' * 64, 'b' * 64, {'A', 'B'}
        def utf(value):
            raw = value.encode('ascii')
            return struct.pack('>H', len(raw)) + raw
        def vote(node, version=2, part='P000', digest=prefix):
            return (struct.pack('>I', version) + utf(node) + utf(part) + struct.pack('>qq', 2, 1)
                    + utf(digest) + utf(member) + struct.pack('>I', 256) + bytes(256))
        def stream(first, second, version=2):
            body = (struct.pack('>II', 0x4f544357, version) + utf(member) + struct.pack('>qqq', 2, 1, 0)
                    + utf(prefix) + utf('GENESIS') + struct.pack('>I', 2)
                    + struct.pack('>I', len(first)) + first + struct.pack('>I', len(second)) + second)
            return struct.pack('>II', 0x4f544353, 2) + struct.pack('>II', len(body), zlib.crc32(body)) + body
        good = stream(vote('A'), vote('B'))
        self.assertEqual([(1, prefix)], SEAL['cumulative_record_metadata'](good, 2, 'P000', nodes))
        bad_cases = [stream(vote('A'), vote('B'), version=1),
                     stream(vote('A', version=1), vote('B')), stream(vote('A'), vote('A')),
                     stream(vote('A'), vote('B', part='P001')),
                     stream(vote('A'), vote('B', digest='c' * 64)), good + b'partial']
        for raw in bad_cases:
            with self.subTest(length=len(raw)), self.assertRaises(ValueError):
                SEAL['cumulative_record_metadata'](raw, 2, 'P000', nodes)

    def test_cold_batch_consistency_requires_exact_retained_tail_and_committed_frontier(self):
        # Synthetic local files exercise only the post-drill consistency
        # checker. They carry no RSA authority and cannot qualify a real P0.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            frames = []
            for seq in range(1, 66):
                raw = bytes((5, 3, 5)) if seq == 1 else bytes((99, 98, 97))
                crc = zlib.crc32(struct.pack('>qq', 4, seq) + raw)
                frames.append(struct.pack('>IqqII', 0x43425731, 4, seq, len(raw), crc) + raw)
            wal = b''.join(frames)
            prefix = hashlib.sha256(frames[0]).hexdigest()
            def utf(value):
                raw = value.encode('ascii')
                return struct.pack('>H', len(raw)) + raw
            record = (struct.pack('>II', 0x4f544357, 2) + utf('a' * 64)
                      + struct.pack('>qqq', 4, 1, 0) + utf(prefix) + utf('GENESIS') + struct.pack('>I', 0))
            commit = (struct.pack('>II', 0x4f544353, 2)
                      + struct.pack('>II', len(record), zlib.crc32(record)) + record)
            originals = []
            for side, node in (('a', 'DemoSvrA'), ('b', 'DemoSvrB')):
                epoch = root / ('data-' + side) / 'DemoSvr' / node / 'P000/epoch-4'
                (epoch / 'commit-index').mkdir(parents=True)
                original = epoch / 'business.wal'
                original.write_bytes(wal)
                (epoch / 'commit-index/commits.wal').write_bytes(commit)
                originals.append(original)
            frontier = root / 'authenticated-fixture-prefix-P000-4.txt'
            frontier.write_text('committed=1 originalA=65 originalB=65 sha256=' + prefix + '\n')
            for name in ('a-cold-home-business-proof', 'b-cold-home-business-proof'):
                (root / name).touch()
            SEAL['verify_cold_batch_prefixes'](root)
            for bad in (wal[:-1], b''.join(frames[:64]), wal + frames[-1], bytes((wal[0] ^ 1,)) + wal[1:]):
                originals[1].write_bytes(bad)
                with self.subTest(tail_bytes=len(bad)), self.assertRaises(ValueError):
                    SEAL['verify_cold_batch_prefixes'](root)
            originals[1].write_bytes(wal)
            frontier.write_text('committed=65 originalA=65 originalB=65 sha256=' + prefix + '\n')
            with self.assertRaises(ValueError):
                SEAL['verify_cold_batch_prefixes'](root)

    def test_cold_batch_proof_marker_cannot_be_replaced_by_single_tail_case(self):
        marker = 'T554_BOTH_COLD_UNCERTIFIED_64_COMMAND_GROUP_RETAINED_HOME_ACK_PASS'
        self.assertIsNotNone(SEAL['COLD_BATCH_TAIL_ACK'].search('..' + marker + '\n'))
        self.assertIsNone(SEAL['COLD_BATCH_TAIL_ACK'].search(marker + ' incomplete\n'))
        self.assertIsNone(SEAL['COLD_TAIL_ACK'].search(marker + '\n'))

    def test_returned_voters_need_distinct_live_actual_roles(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'DemoSvrA.actual-role-proof').write_text('session=1 roles=256 writers=128\n')
            (root / 'DemoSvrB.actual-role-proof').write_text('session=2 roles=256 writers=128\n')
            state = root / 'voter-states-before-cleanup.txt'
            state.write_text('survivor=alive returned=alive stableMillis=2000\n')
            SEAL['verify_live_role_census'](root)
            for bad in ('session=1 roles=256 writers=128\n', 'session=2 roles=255 writers=128\n',
                        'session=2 roles=256 writers=127\n'):
                (root / 'DemoSvrB.actual-role-proof').write_text(bad)
                with self.assertRaises(ValueError):
                    SEAL['verify_live_role_census'](root)
            (root / 'DemoSvrB.actual-role-proof').write_text('session=2 roles=256 writers=128\n')
            state.write_text('survivor=alive returned=dead stableMillis=2000\n')
            with self.assertRaises(ValueError):
                SEAL['verify_live_role_census'](root)

    def test_normal_async_backup_expiry_requires_exact_survivor_proof(self):
        marker = 'T554_NORMAL_DUAL_ASYNC_BACKUP_EXPIRY_PRESERVES_ACK_AND_CONTINUES_PASS'
        self.assertIsNotNone(SEAL['NORMAL_ASYNC_BACKUP_EXPIRY'].search('..' + marker + '\n'))
        self.assertIsNone(SEAL['NORMAL_ASYNC_BACKUP_EXPIRY'].search(marker + ' pending\n'))

    def test_mixed_strict_tail_proof_cannot_be_replaced_by_older_async_marker(self):
        marker = 'T554_NORMAL_DUAL_ASYNC_BACKUP_EXPIRY_PRESERVES_ACK_AND_EXCLUDES_STRICT_TAIL_PASS'
        older = 'T554_NORMAL_DUAL_ASYNC_BACKUP_EXPIRY_PRESERVES_ACK_AND_CONTINUES_PASS'
        self.assertIsNotNone(SEAL['NORMAL_ASYNC_MIXED_STRICT_TAIL'].search('..' + marker + '\n'))
        self.assertIsNone(SEAL['NORMAL_ASYNC_MIXED_STRICT_TAIL'].search(marker + ' incomplete\n'))
        self.assertIsNone(SEAL['NORMAL_ASYNC_MIXED_STRICT_TAIL'].search(older + '\n'))
        self.assertIsNone(SEAL['NORMAL_ASYNC_BACKUP_EXPIRY'].search(marker + '\n'))

    def test_normal_async_ack_and_kill_require_complete_proof_markers(self):
        markers = {
            'NORMAL_ASYNC_ACK': ('T554_NORMAL_DUAL_ASYNC_BACKUP_OUTAGE_PRESERVES_LOCAL_ACK_PASS '
                                 'sameEpoch=2 bothCommittedHeads=2 appliedOnce=true originalRisk=true'),
            'NORMAL_ASYNC_KILL': ('T554_NORMAL_DUAL_ASYNC_PRIMARY_SIGKILL_AFTER_LOCAL_ACK_REAL_WITNESS_HOME_PASS '
                                  'backupCommittedHead=1 abandonedLocalHead=2 originalPrimaryWalUnchanged=true '
                                  'backupCommittedPrefixUnchanged=true inflightTailExcluded=true home128Each=true'),
        }
        for name, marker in markers.items():
            with self.subTest(marker=name):
                self.assertIsNotNone(SEAL[name].search('...' + marker + '\n'))
                self.assertIsNone(SEAL[name].search(marker + ' incomplete\n'))

    def test_cumulative_async_loss_marker_preserves_the_actual_backup_frontier(self):
        for head in (1, 2):
            marker = ('T554_NORMAL_DUAL_ASYNC_PRIMARY_SIGKILL_AFTER_LOCAL_ACK_REAL_WITNESS_HOME_PASS '
                      'backupCommittedHead=' + str(head) + ' originalLocalHead=2 originalPrimaryWalUnchanged=true '
                      'backupCommittedPrefixUnchanged=true uncommittedTailExcluded=true home128Each=true')
            self.assertIsNotNone(SEAL['NORMAL_ASYNC_KILL_CUMULATIVE'].search('..' + marker + '\n'))
            self.assertIsNone(SEAL['NORMAL_ASYNC_KILL'].search(marker + '\n'))
            self.assertIsNone(SEAL['NORMAL_ASYNC_KILL_CUMULATIVE'].search(marker + ' incomplete\n'))
        self.assertIsNone(SEAL['NORMAL_ASYNC_KILL_CUMULATIVE'].search(marker.replace('backupCommittedHead=2', 'backupCommittedHead=3') + '\n'))

    def test_async_primary_loss_allows_only_the_exact_original_inflight_tail(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original = b'original-prefix-and-local-tail'
            prefix = b'original-prefix'
            (root / 'a-original-local-acked.wal').write_bytes(original)
            (root / 'b-original-committed-prefix.wal').write_bytes(prefix)
            primary = root / 'data-a/DemoSvr/DemoSvrA/P000/epoch-2/business.wal'
            backup = root / 'data-b/DemoSvr/DemoSvrB/P000/epoch-2/business.wal'
            primary.parent.mkdir(parents=True)
            backup.parent.mkdir(parents=True)
            primary.write_bytes(original)
            (root / 'a-home-business-proof').touch()
            for raw in (prefix, original):
                backup.write_bytes(raw)
                SEAL['verify_normal_async_primary_prefixes'](root)
            for raw in (b'', b'changed-prefix', prefix + b'-unknown-tail'):
                backup.write_bytes(raw)
                with self.subTest(backup=raw), self.assertRaises(ValueError):
                    SEAL['verify_normal_async_primary_prefixes'](root)
            backup.write_bytes(prefix)
            primary.write_bytes(prefix)
            with self.assertRaises(ValueError):
                SEAL['verify_normal_async_primary_prefixes'](root)

    def test_cold_tail_ack_accepts_only_complete_physical_proof_marker(self):
        marker = 'T554_BOTH_COLD_STRICT_TAILS_SIGNED_PREFIX_HOME_AND_BUSINESS_ACK_PASS'
        for prefix in ('', '....'):
            self.assertIsNotNone(SEAL['COLD_TAIL_ACK'].search(prefix + marker + '\n'))
        self.assertIsNone(SEAL['COLD_TAIL_ACK'].search(marker + ' incomplete\n'))

    def test_blocked_notice_ack_accepts_junit_progress_dots(self):
        marker = ('T554_BLOCKED_POISON_NOTICE_OTHER_PARTITION_PHYSICAL_HOME_ACK_PASS '
                  'blocked=P001 recovered=P000')
        for prefix in ('', '........'):
            with self.subTest(prefix=prefix):
                self.assertEqual([('P001', 'P000')],
                                 SEAL['BLOCKED_NOTICE_ACK'].findall(prefix + marker + '\n'))
        self.assertEqual([], SEAL['BLOCKED_NOTICE_ACK'].findall(marker + ' malformed\n'))

    def test_public_physical_bytes_are_hashed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'business.wal').write_bytes(b'physical-test-bytes')
            self.assertEqual({'business.wal': hashlib.sha256(b'physical-test-bytes').hexdigest()},
                             SEAL['evidence_hashes'](root))

    def test_private_identity_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('node.pk8', 'source.hmac'):
                with self.subTest(name=name):
                    path = root / name
                    path.write_bytes(b'test-only')
                    with self.assertRaises(ValueError):
                        SEAL['evidence_hashes'](root)
                    path.unlink()

    def test_symbolic_directories_and_missing_evidence_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'physical'
            directory.mkdir()
            (directory / 'linked').symlink_to(root, target_is_directory=True)
            with self.assertRaises(ValueError):
                SEAL['evidence_hashes'](directory)
            with self.assertRaises(ValueError):
                SEAL['evidence_hashes'](root / 'missing')


if __name__ == '__main__':
    unittest.main()

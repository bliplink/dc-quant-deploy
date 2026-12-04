package com.app.dc.service.state;

import java.util.*;

/** Offline snapshot-scan cost, against original or reviewed production classes.
 * No cluster role, ACK, RPC throughput or recovery qualification is provided. */
public final class OrderPartitionSnapshotScanCheck {
    private static long median(List<Long> values) {
        Collections.sort(values); return values.get(values.size() / 2);
    }

    public static void main(String[] args) throws Exception {
        int perPartition = args.length == 0 ? 10000 : Integer.parseInt(args[0]);
        if (perPartition < 1 || perPartition > 100000) throw new IllegalArgumentException("bounded ten-partition fixture");
        OrderClientIdempotencyRegistry ids = OrderTenTenantRetentionCapacityCheck.registry(perPartition * 10 + 1);
        long now = System.currentTimeMillis();
        for (int part = 0; part < 10; part++) {
            List<OrderClientReservationSnapshot> rows = new ArrayList<>(perPartition);
            for (int i = 0; i < perPartition; i++) rows.add(OrderTenTenantRetentionCapacityCheck.row(part, i, now));
            ids.restorePartition(OrderTenTenantRetentionCapacityCheck.PARTS[part], rows);
        }
        List<Long> snapshots = new ArrayList<>(), replacements = new ArrayList<>();
        for (int round = 0; round < 8; round++) {
            long begin = System.nanoTime();
            for (int number = 128; number < 256; number++)
                if (!ids.snapshotPartition(String.format(Locale.ROOT, "P%03d", number)).isEmpty())
                    throw new AssertionError("Unrelated partition leaked into snapshot");
            long snapshotTime = System.nanoTime() - begin;
            begin = System.nanoTime();
            for (int number = 128; number < 256; number++)
                ids.restorePartition(String.format(Locale.ROOT, "P%03d", number), Collections.emptyList());
            long replacementTime = System.nanoTime() - begin;
            if (round >= 3) { snapshots.add(snapshotTime); replacements.add(replacementTime); }
        }
        for (String partition : OrderTenTenantRetentionCapacityCheck.PARTS)
            if (ids.snapshotPartition(partition).size() != perPartition)
                throw new AssertionError("Unrelated partition restore dropped customer request IDs");
        System.out.println("scope=OFFLINE_BUSINESS_SCAN_ONLY_NO_RPC_THROUGHPUT_OR_CLUSTER_ACK rows=" + perPartition * 10
                + " emptyPartitions=128 measuredRounds=5 medianSnapshotNanos=" + median(snapshots)
                + " medianRestoreNanos=" + median(replacements) + " retainedRowsUnchanged=true");
    }
}

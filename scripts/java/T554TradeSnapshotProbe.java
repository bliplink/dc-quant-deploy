package com.app.dc.service.state;

import com.app.common.replication.SnapshotTransferIntegrity;
import com.app.common.replication.StateMachineRecoveryCoordinator.RecoveryRequest;
import java.nio.file.Paths;
import java.util.Arrays;

/** Offline admission probe using only the candidate's own classes and libraries. */
public final class T554TradeSnapshotProbe {
    public static void main(String[] args) throws Exception {
        TradePartitionSnapshot image = new TradePartitionSnapshot();
        image.setPartitionId("P090");
        image.setSnapshotId("preflight");
        image.setEpoch(3);
        image.setSnapshotSeq(0);
        image.setCommittedStateEpoch(0);
        image.setCommittedStateSeq(0);
        image.setLocations(Arrays.asList("tenant-A"));
        char[] suffix = new char[512];
        Arrays.fill(suffix, 'a');
        String tail = new String(suffix);
        for (int i = 0; i < 265000; i++)
            image.getExecutionDedupe().getTerminalOrders().add("tenant-A/order-" + i + tail);
        long limit = 32L * 1024 * 1024;
        byte[] wire = TradeSnapshotWireFormat.encodeDomain(image, limit);
        if (wire.length == 0 || wire.length > limit
                || TradeSnapshotWireFormat.decode(wire).length <= 128 * 1024 * 1024)
            throw new IllegalStateException("Trade snapshot did not exercise the full recovery bounds");
        RecoveryRequest request = RecoveryRequest.opaqueFrames("P090", 2, 7, 3, 0, 3, 0,
                Paths.get("/tmp/preflight"), SnapshotTransferIntegrity.sha256(wire), limit, false);
        TradePartitionSnapshot restored = TradeSnapshotInboundProof.validate(request, image.getSnapshotId(), wire);
        if (!image.getExecutionDedupe().getTerminalOrders().equals(restored.getExecutionDedupe().getTerminalOrders())
                || !image.getLocations().equals(restored.getLocations()))
            throw new IllegalStateException("Trade snapshot contents changed");
        System.out.println("T554_TRADE_SNAPSHOT_265000_RECEIPTS_RESTORED_PASS");
    }
}

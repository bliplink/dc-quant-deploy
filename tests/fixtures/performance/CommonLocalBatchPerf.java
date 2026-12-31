package com.app.common.replication;

import java.util.Arrays;
import static com.app.common.replication.CommonCommitPerf.check;

/** Compile only for candidates with the package-private async group trial. */
public final class CommonLocalBatchPerf implements CommonCommitPerf.LocalBatch {
    public long submit(CertifiedBusinessCommandRegistry registry,String id,int size,long previous,
            int bytes,CertifiedBusinessCommandBoundary.BatchCommandEncoder staged,CommonCommitPerf run)throws Exception {
        return registry.commitAsyncBatchThenApply(id,size,bytes,staged,(commands,receipts)->{
            check(receipts.size()==size && commands.size()==size);
            for(int j=0;j<size;j++){
                long seq=previous+j+1;
                DurableWalLocalAckGate.Confirmed r=receipts.get(j);
                check(!r.quorumDurable && DurableWalLocalAckGate.MODE.equals(r.durabilityMode));
                check(r.partition.equals(id) && r.epoch==1 && r.sequence==seq);
                check(Arrays.equals(commands.get(j),run.payload(id,seq)));
            }
            return receipts.get(size-1).sequence;
        });
    }
}

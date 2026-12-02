import com.app.common.utils.PResult;
import com.app.dc.fix.message.ExecutionReport;
import com.app.dc.service.order.ExecutionDeduplicator;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicLong;

/** Business-state capacity only; not transaction throughput or HA authority. */
public final class T554TradeReceiptIndexCapacity {
    public static void main(String[] ignored)throws Exception{
        final int entries=1050000;
        long started=System.nanoTime();
        try(ExecutionDeduplicator index=new ExecutionDeduplicator()){
            PResult original=new PResult();original.info1="0.01";original.info2="1.25";
            for(int i=0;i<entries;i++){
                String tenant=(i&1)==0?"TENANT_A":"TENANT_AB";
                index.markApplied(tenant+'\u001f'+"exec-"+i,original);
                ExecutionReport end=new ExecutionReport();end.setLocation(tenant);end.setOrderID("order-"+i);
                end.setExecType("Trade_Cancel");end.setOrdStatus("Cancelled");index.markLifecycle(end);
            }
            if(index.appliedReceiptCount()!=entries ||index.terminalReceiptCount()!=entries)
                throw new AssertionError("Committed receipt or terminal guard expired");
            if(!"0.01".equals(index.appliedResult("TENANT_A\u001fexec-0").info1)
                    ||!"1.25".equals(index.appliedResult("TENANT_AB\u001fexec-1").info2))
                throw new AssertionError("The oldest economic result was lost");
            ExecutionReport retry=new ExecutionReport();retry.setLocation("TENANT_A");retry.setOrderID("order-0");retry.setExecType("Newing");
            if(!index.isStaleNewing(retry))throw new AssertionError("The oldest terminal guard was lost");
            AtomicLong applied=new AtomicLong(),terminal=new AtomicLong();
            index.forEachApplied(Arrays.asList("TENANT_A","TENANT_AB"),(key,value)->{
                if(!"0.01".equals(value.info1)||!"1.25".equals(value.info2))throw new AssertionError("Economic result changed");
                applied.incrementAndGet();
            });
            index.forEachTerminalOrder(Arrays.asList("TENANT_A","TENANT_AB"),key->terminal.incrementAndGet());
            if(applied.get()!=entries ||terminal.get()!=entries)throw new AssertionError("Streaming snapshot omitted receipts");
            if(Runtime.getRuntime().maxMemory()>96L*1024*1024)throw new AssertionError("96 MiB heap boundary not applied");
            System.out.println("scope=OFFLINE_RECEIPT_INDEX_CAPACITY_NOT_TRANSACTION_PERFORMANCE_OR_HA");
            System.out.println("applied="+applied.get()+" terminal="+terminal.get()+" max_heap="+Runtime.getRuntime().maxMemory());
            System.out.println("elapsed_ms="+java.util.concurrent.TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-started));
        }
        System.out.println("status=PASS");
    }
}

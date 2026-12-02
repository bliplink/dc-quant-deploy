import com.app.common.utils.PResult;
import com.app.dc.fix.message.ExecutionReport;
import com.app.dc.service.order.ExecutionDeduplicator;
import java.lang.reflect.Field;
import java.util.Set;
import java.util.TreeSet;

/** Offline business invariant, not a Common recovery certificate. */
public final class T554TradeDedupeIsolation {
    private static ExecutionDeduplicator node() throws Exception {
        ExecutionDeduplicator result = new ExecutionDeduplicator();
        Field limit = ExecutionDeduplicator.class.getDeclaredField("maxEntries");
        limit.setAccessible(true);
        limit.setInt(result, 1000);
        return result;
    }

    private static void tenant(ExecutionDeduplicator node, String location) {
        for (int i = 0; i < 1000; i++) {
            // These model already committed business mutations. No expiry
            // mutation was submitted, so another partition cannot delete them.
            node.markApplied(location + '\u001f' + "exec-" + i, new PResult());
            ExecutionReport terminal = new ExecutionReport();
            terminal.setLocation(location);
            terminal.setOrderID("order-" + i);
            terminal.setExecType("Trade_Cancel");
            terminal.setOrdStatus("Cancelled");
            node.markLifecycle(terminal);
        }
    }

    private static Set<String> applied(ExecutionDeduplicator.Snapshot state) {
        Set<String> keys = new TreeSet<>();
        for (ExecutionDeduplicator.AppliedEntry entry : state.getApplied()) keys.add(entry.getKey());
        return keys;
    }

    public static void main(String[] ignored) throws Exception {
        ExecutionDeduplicator left = node(), right = node();
        tenant(left, "TENANT_A"); tenant(left, "TENANT_B");
        tenant(right, "TENANT_B"); tenant(right, "TENANT_A");
        boolean safe = true;
        for (String location : new String[] {"TENANT_A", "TENANT_B"}) {
            ExecutionDeduplicator.Snapshot a = left.snapshot(location), b = right.snapshot(location);
            Set<String> aApplied = applied(a), bApplied = applied(b);
            Set<String> aTerminal = new TreeSet<>(a.getTerminalOrders());
            Set<String> bTerminal = new TreeSet<>(b.getTerminalOrders());
            boolean equal = aApplied.equals(bApplied) && aTerminal.equals(bTerminal);
            boolean retained = aApplied.size() == 1000 && bApplied.size() == 1000
                    && aTerminal.size() == 1000 && bTerminal.size() == 1000;
            System.out.println(location + " applied_left=" + aApplied.size()
                    + " applied_right=" + bApplied.size() + " terminal_left=" + aTerminal.size()
                    + " terminal_right=" + bTerminal.size() + " equal=" + equal
                    + " retained_without_expiry=" + retained);
            safe &= equal && retained;
        }
        System.out.println("scope=OFFLINE_BUSINESS_INVARIANT_NOT_RECOVERY_AUTHORITY");
        System.out.println("status=" + (safe ? "PASS" : "NO_GO"));
        if (!safe) System.exit(1);
    }
}

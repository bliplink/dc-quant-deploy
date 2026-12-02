import java.lang.instrument.Instrumentation;
import java.lang.reflect.Field;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.Map;

/** Scalar diagnostic only: no receipt payloads, mutation, eviction or recovery grant. */
public final class T554TradeDedupeCapacityReadAgent {
    private static Object field(Object bean, String name) throws Exception {
        Field field=bean.getClass().getDeclaredField(name);
        field.setAccessible(true);
        return field.get(bean);
    }

    public static void agentmain(String argument, Instrumentation unused) throws Exception {
        Path output=Paths.get(argument);
        if(!output.isAbsolute() ||Files.exists(output))
            throw new IllegalArgumentException("Fresh absolute diagnostic output required");
        Class<?> type=Class.forName("com.app.dc.service.order.ExecutionDeduplicator");
        Object bean=Class.forName("com.app.dc.signal.SpringContextHolder")
                .getMethod("getBean",Class.class).invoke(null,type);
        // Concurrent map sizes are approximate observations, not a durable snapshot.
        // Do not scan the global insertion queues or copy the execution maps.
        StringBuilder rows=new StringBuilder("scope=APPROXIMATE_CAPACITY_NOT_RECOVERY_AUTHORITY\n");
        rows.append("at_millis=").append(System.currentTimeMillis()).append('\n');
        rows.append("max_entries=").append(field(bean,"maxEntries")).append('\n');
        try {
            java.lang.reflect.Method count=type.getMethod("appliedReceiptCount");
            rows.append("index_kind=1\n"); // disposable derived index, legacy max_entries is NOT an expiry cap
            rows.append("applied=").append(count.invoke(bean)).append('\n');
            rows.append("terminalOrders=").append(type.getMethod("terminalReceiptCount").invoke(bean)).append('\n');
            rows.append("keysByLocation=").append(((java.util.Set<?>)type.getMethod("snapshotLocations").invoke(bean)).size()).append('\n');
        } catch(NoSuchMethodException legacy) {
            rows.append("index_kind=0\n");
            for(String name:new String[]{"applied","terminalOrders","originalNewingFingerprints","keysByLocation"})
                rows.append(name).append('=').append(((Map<?,?>)field(bean,name)).size()).append('\n');
        }
        Files.write(output,rows.toString().getBytes(StandardCharsets.US_ASCII),
                StandardOpenOption.CREATE_NEW,StandardOpenOption.WRITE);
    }
}

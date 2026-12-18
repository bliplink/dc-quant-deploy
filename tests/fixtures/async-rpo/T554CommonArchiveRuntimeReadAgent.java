import java.lang.instrument.Instrumentation;
import java.lang.reflect.Field;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardOpenOption;
import java.io.InputStream;
import java.security.MessageDigest;
import java.util.Locale;

/** Read-only installed roles, loaded JAR and existing archive-worker settings.
 * A distinct agent name avoids reusing an older loaded diagnostic class.
 * No transformer, setters, grants, business calls or source-data writes.
 */
public final class T554CommonArchiveRuntimeReadAgent {
    private static Object field(Object value,String name)throws Exception {
        Field member=value.getClass().getDeclaredField(name);member.setAccessible(true);return member.get(value);
    }
    private static String jarHash(Class<?> type)throws Exception {
        Path jar=Paths.get(type.getProtectionDomain().getCodeSource().getLocation().toURI());
        if(!Files.isRegularFile(jar) ||Files.isSymbolicLink(jar))
            throw new IllegalStateException("Loaded Common must come from its original regular JAR");
        MessageDigest digest=MessageDigest.getInstance("SHA-256");
        try(InputStream input=Files.newInputStream(jar)){
            byte[] buffer=new byte[32768];int count;
            while((count=input.read(buffer))!=-1)digest.update(buffer,0,count);
        }
        StringBuilder out=new StringBuilder();
        for(byte b:digest.digest())out.append(String.format(Locale.ROOT,"%02x",b&255));return out.toString();
    }
    static long installedSegmentBytes(Object runtime)throws Exception {
        synchronized(runtime) {
            java.util.Map<?,?> partitions=(java.util.Map<?,?>)field(runtime,"partitions");
            if(partitions.size()!=256)throw new IllegalStateException("Incomplete strict partition census");
            long size=-1;
            for(int i=0;i<256;i++){
                Object partition=partitions.get(String.format(Locale.ROOT,"P%03d",i));
                long actual=(Long)field(field(partition,"wal"),"segmentBytes");
                if(actual<0 || (size>=0 && size!=actual))
                    throw new IllegalStateException("Inconsistent installed strict WAL segment sizes");
                size=actual;
            }
            return size;
        }
    }
    public static void agentmain(String output,Instrumentation unused)throws Exception {
        T554CommonPhysicalCensusReadAgent.agentmain(output,unused);
        Class<?> runtime=Class.forName("com.app.common.replication.CommonCertifiedNodeRuntime");
        Class<?> bindingType=Class.forName("com.app.common.replication.CommonCertifiedFirstReadyE2NodeBinding");
        Object binding=Class.forName("com.app.dc.signal.SpringContextHolder").getMethod("getBean",Class.class).invoke(null,bindingType);
        Object worker=field(binding,"returns");
        StringBuilder report=new StringBuilder("loaded_common_jar_sha256=").append(jarHash(runtime)).append('\n');
        report.append("archive_worker_present=").append(worker!=null).append('\n');
        if(worker!=null){
            report.append("worker_common_jar_sha256=").append(jarHash(worker.getClass())).append('\n');
            Object installed=field(worker,"runtime");
            java.util.concurrent.ScheduledExecutorService archive=
                    (java.util.concurrent.ScheduledExecutorService)field(worker,"archiveWorker");
            report.append("archive_worker_shutdown=").append(archive.isShutdown()).append('\n');
            report.append("archive_last_rejected=").append(field(worker,"archiveRejection")!=null).append('\n');
            report.append("audit_rollover_bytes=").append(field(worker,"auditRolloverBytes")).append('\n');
            report.append("rotation_bytes=").append(installedSegmentBytes(installed)).append('\n');
        }
        Files.write(Paths.get(output),report.toString().getBytes(StandardCharsets.UTF_8),StandardOpenOption.APPEND);
    }
}

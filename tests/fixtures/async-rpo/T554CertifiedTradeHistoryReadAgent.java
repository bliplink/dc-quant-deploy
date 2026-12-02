import java.io.*;
import java.lang.instrument.Instrumentation;
import java.lang.reflect.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.MessageDigest;
import java.util.*;
import java.util.zip.GZIPOutputStream;

/** Read-only diagnostic export through the existing authenticated Common API.
 * This output is NOT a restore plan, commit proof, ACK or replacement WAL.
 * No transformer, business apply, role change, source deletion or live grant is installed.
 */
public final class T554CertifiedTradeHistoryReadAgent {
    static long number(Object o,String name)throws Exception{return (Long)o.getClass().getField(name).get(o);}
    static Object bean(Class<?> type)throws Exception {
        return Class.forName("com.app.dc.signal.SpringContextHolder").getMethod("getBean",Class.class).invoke(null,type);
    }
    static String sha(Path path)throws Exception {
        MessageDigest d=MessageDigest.getInstance("SHA-256");byte[] b=new byte[65536];
        try(InputStream in=Files.newInputStream(path)){for(int n;(n=in.read(b))!=-1;)d.update(b,0,n);}
        StringBuilder s=new StringBuilder();for(byte b0:d.digest())s.append(String.format(Locale.ROOT,"%02x",b0&255));return s.toString();
    }
    public static void agentmain(String arguments,Instrumentation unused)throws Exception {
        String[] a=arguments.split(",",-1);
        if(a.length<3 ||!a[1].matches("[a-f0-9]{64}"))throw new IllegalArgumentException("Explicit source JAR hash required");
        Path out=Paths.get(a[0]);
        if(!out.isAbsolute() ||Files.exists(out))throw new IllegalArgumentException("New private directory required");
        Class<?> runtimeType=Class.forName("com.app.common.replication.CommonCertifiedNodeRuntime");
        if(!sha(Paths.get(runtimeType.getProtectionDomain().getCodeSource().getLocation().toURI())).equals(a[1]))
            throw new SecurityException("Source Common JAR changed");
        Object runtime=bean(runtimeType);
        if(!"TradeSvr".equals(runtimeType.getMethod("serviceName").invoke(runtime)))throw new SecurityException("Wrong service");
        Object registry=runtimeType.getMethod("requireCertifiedBusinessRegistry").invoke(runtime);
        Method read=registry.getClass().getMethod("readCertifiedCommittedWindow",String.class,long.class,long.class,int.class);
        Method installed=registry.getClass().getMethod("hasInstalledPrimary",String.class);
        Object partitions=bean(Class.forName("com.app.dc.service.state.TradePartitionRuntime"));
        Method partition=partitions.getClass().getMethod("partitionId",String.class);
        Thread.currentThread().setPriority(Thread.MIN_PRIORITY);
        Files.createDirectory(out);
        for(int locationIndex=2;locationIndex<a.length;locationIndex++){
            String location=a[locationIndex];if(!location.matches("[A-Z0-9]{6}"))throw new IllegalArgumentException("Explicit tenant required");
            String p=(String)partition.invoke(partitions,location);
            if(!(Boolean)installed.invoke(registry,p))continue; // advisory only; read independently checks the actual grant
            long deadline=System.nanoTime()+180000000000L;
            Object first=read.invoke(registry,p,0L,0L,1);
            long current=number(first,"epoch"),head=number(first,"committedHead"),e=0,s=0,count=0,total=0;
            Path raw=out.resolve(p+".frames.gz");
            try(DataOutputStream sink=new DataOutputStream(new GZIPOutputStream(Files.newOutputStream(raw,StandardOpenOption.CREATE_NEW),65536))){
                sink.writeInt(0x54353534); // diagnostic format magic, then exact original coordinates + bytes
                while(true){
                    if(System.nanoTime()>deadline)throw new IOException("Diagnostic time budget reached; partial output is not usable");
                    Object page=read.invoke(registry,p,e,s,4096);
                    if(number(page,"epoch")!=current ||number(page,"committedHead")!=head)
                        throw new IOException("Certified current head changed; retry in a fresh directory");
                    List<?> frames=(List<?>)page.getClass().getField("frames").get(page);
                    if(frames.isEmpty())break;
                    for(Object frame:frames){
                        long nextE=number(frame,"epoch"),nextS=number(frame,"sequence");
                        byte[] bytes=(byte[])frame.getClass().getMethod("bytes").invoke(frame);
                        if(nextE<2 ||nextE<e ||nextE==e &&nextS!=s+1 ||nextE>e &&nextS!=1
                                ||bytes.length==0 ||bytes.length>16777216 ||++count>500000 ||(total+=bytes.length)>2147483648L)
                            throw new IOException("Invalid diagnostic sequence or exceeded bounded read budget");
                        sink.writeLong(nextE);sink.writeLong(nextS);sink.writeInt(bytes.length);sink.write(bytes);e=nextE;s=nextS;
                    }
                    Files.write(out.resolve("progress.txt"),(p+" "+e+" "+s+" "+count+" "+total+"\n").getBytes(StandardCharsets.US_ASCII),StandardOpenOption.CREATE,StandardOpenOption.APPEND);
                }
            }
            if(e>current ||e==current &&s!=head ||e<current &&head!=0)throw new IOException("Did not reach the certified current head");
            String result="scope=READ_ONLY_DIAGNOSTIC_NOT_RECOVERY_AUTHORITY\nlocation="+location+"\npartition="+p+
                "\nepoch="+current+"\nhead="+head+"\nframes="+count+"\nbytes="+total+"\nsha256="+sha(raw)+"\nstatus=PASS\n";
            Files.write(out.resolve(p+".properties"),result.getBytes(StandardCharsets.US_ASCII),StandardOpenOption.CREATE_NEW);
        }
        Files.write(out.resolve("completed.txt"),"READ_ONLY_DIAGNOSTIC_FINISHED\n".getBytes(StandardCharsets.US_ASCII),StandardOpenOption.CREATE_NEW);
    }
}

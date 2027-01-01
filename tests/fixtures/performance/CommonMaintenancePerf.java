package com.app.common.replication;

import java.io.IOException;
import java.io.RandomAccessFile;
import java.nio.file.*;
import java.util.Arrays;
import java.util.Locale;

// Scheduling microbenchmark only. No recovery, deletion, private keys or live mounts.
// Use the P003 two-process cold-strict-tails fixture from the independent drill.
public final class CommonMaintenancePerf {
    private static void copy(Path source,Path dest,String name,long min,long max)throws IOException {
        Path file=source.resolve(name);
        if(!file.toRealPath().equals(file) || !Files.isRegularFile(file) ||
                Files.size(file)<min || Files.size(file)>max)throw new IOException("Unexpected P003 fixture: "+name);
        Files.createDirectories(dest.resolve(name).getParent());
        Files.copy(file,dest.resolve(name));
    }
    private static void stage(Path source,Path dest,boolean sparse)throws IOException {
        for(String side:Arrays.asList("a","b")){
            String node="DemoSvr"+side.toUpperCase(Locale.ROOT);
            String prefix="data-"+side+"/DemoSvr/"+node+"/P003/epoch-2/";
            String wal=prefix+"business.wal",index=prefix+"commit-index/commits.wal";
            long size=side.equals("a")?62:31;
            copy(source,dest,wal,size,size);
            copy(source,dest,index,1,16384);
            copy(source,dest,"data-"+side+"/recovery-exchange/DemoSvr/P003/epoch-2/retired/"
                    +node+"-epoch-2.retired-rsa",1,2048);
            // Never feed these artificial sizes to a verifier or recovery.
            if(sparse)for(String file:Arrays.asList(wal,index)){
                try(RandomAccessFile f=new RandomAccessFile(dest.resolve(file).toFile(),"rw")){
                    f.setLength(file.equals(wal)?256L<<20:64L<<20);
                }
            }
        }
    }
    private static long reads()throws IOException {
        for(String line:Files.readAllLines(Paths.get("/proc/thread-self/io")))
            if(line.startsWith("rchar:"))return Long.parseLong(line.substring(6).trim());
        throw new IOException("Linux thread read counters unavailable");
    }
    private static void check(Path root,boolean left)throws Exception {
        try{
            CommonCertifiedStrictHomeHistory.maintenanceDue(
                root.resolve(left?"data-a":"data-b"),root.resolve(left?"data-b":"data-a"),
                "DemoSvr",left?"DemoSvrA":"DemoSvrB",left?"DemoSvrB":"DemoSvrA","P003",4,null,
                System.currentTimeMillis());
            throw new AssertionError("Unequal retirement was not deferred");
        }catch(IOException e){
            if(!e.getMessage().contains("unequal physical tails epoch=2 "+(left?"local=2 peer=1":"local=1 peer=2")))throw e;
        }
    }
    private static void run(Path root,String label)throws Exception {
        long[] nanos=new long[200];
        for(int i=0;i<40;i++)check(root,i%2==0);
        reads();
        long before=reads();
        for(int i=0;i<nanos.length;i++){
            long start=System.nanoTime();
            check(root,i%2==0);
            nanos[i]=System.nanoTime()-start;
        }
        long bytes=reads()-before;
        Arrays.sort(nanos);
        System.out.printf(Locale.ROOT,"fixture=%s checks=%d rchar=%d bytes_per_check=%.1f p50_ms=%.3f p99_ms=%.3f%n",
                label,nanos.length,bytes,bytes/(double)nanos.length,nanos[99]/1e6,nanos[197]/1e6);
        if(bytes<1 || bytes>4096L*nanos.length)throw new AssertionError("Unexpected read volume");
    }
    public static void main(String[] args)throws Exception {
        if(args.length==2){
            stage(Paths.get(args[0]).toRealPath(),Paths.get(args[1]),false);
            return;
        }
        Path source=Paths.get("/bench/p003"),sparse=Files.createTempDirectory("size-only");
        stage(source,sparse,true);
        run(source,"original");
        run(sparse,"sparse-320MiB-per-node");
    }
}

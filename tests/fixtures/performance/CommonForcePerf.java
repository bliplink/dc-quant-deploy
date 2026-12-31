package com.app.common.replication;

import java.nio.ByteBuffer;
import java.nio.channels.FileChannel;
import java.nio.file.*;
import java.util.Arrays;
import java.util.Locale;
import static java.nio.file.StandardOpenOption.*;

/**
 * Filesystem cost probe only. No keys, commit receipts or live WAL files.
 * Compare the append pattern with atomic replacement of a small side file.
 */
public final class CommonForcePerf {
    private static final int RUNS=Integer.getInteger("forceRuns",5000),WARM=500;
    private static final String[] STEPS={"append_and_force", "open_write_force_close",
            "atomic_replace", "directory_force", "total"};
    private static void write(FileChannel file,ByteBuffer data)throws Exception {
        data.rewind();
        while(data.hasRemaining())file.write(data);
        file.force(true);
    }
    public static void main(String[] args)throws Exception {
        if(RUNS<100 || RUNS>200000)throw new IllegalArgumentException("forceRuns outside 100..200000");
        Path dir=Files.createTempDirectory("common-force-");
        Path log=dir.resolve("append.dat"),pending=dir.resolve("pending.dat"),dest=dir.resolve("current.dat");
        ByteBuffer payload=ByteBuffer.allocate(4608),metadata=ByteBuffer.allocate(512);
        long[][] samples=new long[STEPS.length][RUNS];
        try(FileChannel wal=FileChannel.open(log,CREATE_NEW,WRITE)){
            for(int i=-WARM;i<RUNS;i++){
                payload.putInt(0,i);metadata.putInt(0,i);
                long a=System.nanoTime();
                write(wal,payload);
                long b=System.nanoTime();
                try(FileChannel file=FileChannel.open(pending,CREATE_NEW,WRITE)){write(file,metadata);}
                long c=System.nanoTime();
                Files.move(pending,dest,StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING);
                long d=System.nanoTime();
                try(FileChannel directory=FileChannel.open(dir,READ)){directory.force(true);}
                long e=System.nanoTime();
                if(i>=0){
                    samples[0][i]=b-a;samples[1][i]=c-b;samples[2][i]=d-c;
                    samples[3][i]=e-d;samples[4][i]=e-a;
                }
            }
            if(wal.size()!=(long)(WARM+RUNS)*payload.capacity() ||
                    ByteBuffer.wrap(Files.readAllBytes(dest)).getInt()!=RUNS-1)
                throw new AssertionError("unexpected append length or side file contents");
        }finally{
            Files.deleteIfExists(pending);Files.deleteIfExists(dest);
            Files.deleteIfExists(log);Files.deleteIfExists(dir);
        }
        for(int i=0;i<samples.length;i++){
            long[] a=samples[i];
            Arrays.sort(a);
            System.out.printf(Locale.ROOT,"%s n=%d mean_us=%.2f p50_us=%.2f p99_us=%.2f max_us=%.2f above_20ms=%d%n",
                    STEPS[i],RUNS,Arrays.stream(a).average().getAsDouble()/1000.0,
                    a[RUNS/2-1]/1000.0,a[RUNS*99/100-1]/1000.0,a[RUNS-1]/1000.0,Arrays.stream(a).filter(v->v>20000000L).count());
        }
    }
}

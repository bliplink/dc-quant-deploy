package com.app.common.replication;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Locale;

/** Measures the first physical tail read separately from opening and forcing.
 * This fixture has no commit index. It never publishes an ACK or READY.
 */
public final class CommonWalReopenPerf {
    private static void delayedCopy(CommonFileBusinessWal wal,long after)throws Exception {
        CommonFileBusinessWal.ForcedPrefix previous=wal.captureForcedPrefix(1,after);
        List<byte[]> group=Collections.nCopies(2,new byte[1024]);
        for(int i=0;i<32;i++){
            long begin=after+2*i;
            DurableWalGroupCommit.forceThenPublish(1,begin+1,group,wal.writer());
            wal.readCertifiedWindow(1,begin+2,wal.requireFsyncedPrefix(1,begin+2),begin,2,1048576);
        }
        String prefix=wal.requireFsyncedPrefix(1,after+64);
        java.lang.reflect.Method retain=null;
        try{
            retain=CommonFileBusinessWal.class.getDeclaredMethod("retainAsyncCopyPosition",
                    CommonFileBusinessWal.ForcedPrefix.class,long.class,long.class);
        }catch(NoSuchMethodException baseline){ /* compare an older, unmodified candidate */ }
        long start=System.nanoTime();
        if(retain!=null)retain.invoke(wal,previous,1L,after);
        List<CommonFileBusinessWal.CommittedWalFrame> frames=wal.readCertifiedWindow(1,after+64,prefix,after,64,1048576);
        long duration=System.nanoTime()-start;
        if(frames.size()!=64)throw new AssertionError("short async copy");
        for(int i=0;i<64;i++)if(frames.get(i).sequence!=after+i+1 ||
                !Arrays.equals(frames.get(i).bytes(),group.get(0)))throw new AssertionError("wrong async history");
        System.out.printf(Locale.ROOT,"after=%d copyFrames=64 retainedPosition=%b copyMs=%.3f%n",
                after,retain!=null,duration/1e6);
    }

    // The 16-entry hot position cache is shared by projection, replica and
    // point reads. Interleave enough tail reads to evict the delayed reader.
    private static void laggedReader(CommonFileBusinessWal wal,int n)throws Exception {
        String hash=wal.requireFsyncedPrefix(1,n);
        long[] ns=new long[9];
        for(int i=0;i<ns.length;i++){
            int after=n-4096+i*7;
            for(int j=n-48;j<n-16;j++)
                wal.readCertifiedWindow(1,n,hash,j,1,1048576);
            long start=System.nanoTime();
            List<CommonFileBusinessWal.CommittedWalFrame> window=wal.readCertifiedWindow(
                    1,n,hash,after,16,1048576);
            ns[i]=System.nanoTime()-start;
            if(window.size()!=16)throw new AssertionError("short delayed read");
            for(int j=0;j<16;j++)
                if(window.get(j).sequence!=after+j+1 || !Arrays.equals(window.get(j).bytes(),new byte[1024]))
                    throw new AssertionError("unexpected delayed frame");
        }
        Arrays.sort(ns);
        System.out.printf(Locale.ROOT,"frames=%d delayed_reader_samples=%d medianMs=%.3f maxMs=%.3f%n",
                n,ns.length,ns[ns.length/2]/1e6,ns[ns.length-1]/1e6);
    }

    public static void main(String[] args)throws Exception {
        Path dir=Files.createTempDirectory("otc-reopen-");
        Path file=dir.resolve("business.wal");
        int n=262144;
        try{
            try(CommonFileBusinessWal wal=new CommonFileBusinessWal(file,1)){
                List<byte[]> group=Collections.nCopies(64,new byte[1024]);
                for(int i=1;i<=n;i+=64)
                    DurableWalGroupCommit.forceThenPublish(1,i,group,wal.writer());
            }
            try(CommonFileBusinessWal wal=new CommonFileBusinessWal(file,1)){
                laggedReader(wal,n);
            }
            for(int i=0;i<5;i++){
                long start=System.nanoTime();
                try(CommonFileBusinessWal wal=new CommonFileBusinessWal(file,1)){
                    long open=System.nanoTime();
                    byte[] raw={21,42};
                    wal.appendUnforced(1,++n,raw);
                    wal.forcePending();
                    String digest=wal.requireFsyncedPrefix(1,n);
                    long force=System.nanoTime();
                    List<CommonFileBusinessWal.CommittedWalFrame> rows=wal.readCertifiedWindow(
                            1,n,digest,n-1,1,DurableWalGroupCommit.MAX_PAYLOAD_BYTES);
                    if(rows.size()!=1 || rows.get(0).sequence!=n || !Arrays.equals(rows.get(0).bytes(),raw))
                        throw new AssertionError("wrong WAL tail after reopen");
                    long read=System.nanoTime();
                    System.out.printf(Locale.ROOT,"frames=%d openMs=%.3f forceMs=%.3f firstReadMs=%.3f%n",
                            n,(open-start)/1e6,(force-open)/1e6,(read-force)/1e6);
                }
            }
            try(CommonFileBusinessWal wal=new CommonFileBusinessWal(file,1)){
                for(int i=0;i<4;i++){
                    delayedCopy(wal,n);
                    n+=64;
                }
            }
        }finally{
            Files.deleteIfExists(file);
            Files.deleteIfExists(dir);
        }
    }
}

package com.app.common.replication;

import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.locks.LockSupport;
import static com.app.common.replication.CommonCommitPerf.check;

/**
 * Independent pairs of WAL lanes with six dependent commands per synthetic request. This is a
 * storage workload only. It does not implement trading, RPC or business apply.
 * Ready commands from distinct requests may always share one physical batch.
 */
final class CommonDependencyPerf {
    private static final int[] ROUTE={0,1,0,0,1,0};
    private static final int[] WRITES={4,2};
    private static final class Request {
        final int index;
        int step;
        long readyAt;
        Request(int index,long due){this.index=index;this.readyAt=due;}
    }

    private final List<BlockingQueue<Request>> queues=new ArrayList<>();
    private final String[] ids;
    private final int count,rate,warm,cap;
    private final boolean async;
    private final CommonCommitPerf run;
    private final CertifiedBusinessCommandRegistry registry;
    private final long[] completed;
    private final int[] commits;
    private final int pairs;
    private final long[][] waiting,processing;
    private volatile long start;

    CommonDependencyPerf(CommonCommitPerf run,CertifiedBusinessCommandRegistry registry,
                         Set<String> partitions,int count,int rate,int warm,int cap,boolean async){
        pairs=partitions.size()/2;
        check(pairs>0 && partitions.size()==2*pairs && count>0 && count%pairs==0 && rate>0);
        this.ids=partitions.toArray(new String[0]);
        this.count=count;this.rate=rate;this.warm=warm;this.cap=cap;this.async=async;
        this.run=run;this.registry=registry;
        completed=new long[count];
        commits=new int[ids.length];
        waiting=new long[ROUTE.length][count];
        processing=new long[ROUTE.length][count];
        for(int k=0;k<ids.length;k++)queues.add(new ArrayBlockingQueue<>(count/pairs));
    }

    private void lane(int k,CyclicBarrier ready,CertifiedBusinessCommandBoundary writer)throws Exception{
        long seq=0;
        for(int i=0;i<warm;i++)seq=run.commit(registry,ids[k],async,1,seq);
        check(writer.withCertifiedSnapshot((p,e,s)->s)==seq);
        List<Request> batch=new ArrayList<>(cap);
        BlockingQueue<Request> input=queues.get(k);
        ready.await(120,TimeUnit.SECONDS);
        int remaining=count/pairs*WRITES[k%2];
        while(remaining>0){
            batch.clear();
            Request first=input.poll(30,TimeUnit.SECONDS);
            if(first==null)throw new IllegalStateException("missing dependent command");
            batch.add(first);
            input.drainTo(batch,cap-1);
            for(Request r:batch)check(2*(r.index%pairs)+ROUTE[r.step]==k);
            long begin=System.nanoTime();
            seq=run.commit(registry,ids[k],async,batch.size(),seq);
            long ack=System.nanoTime();
            commits[k]++;
            remaining-=batch.size();
            for(Request r:batch){
                waiting[r.step][r.index]=begin-r.readyAt;
                processing[r.step][r.index]=ack-begin;
                r.readyAt=ack;
                if(++r.step==ROUTE.length){
                    check(completed[r.index]==0);
                    completed[r.index]=ack;
                }else queues.get(2*(r.index%pairs)+ROUTE[r.step]).add(r);
            }
        }
        check(remaining==0 && seq==warm+count/pairs*WRITES[k%2]);
    }

    void measure(Map<String,CertifiedBusinessCommandBoundary> writers,
                 Map<String,CommonCertifiedPartitionRuntime> primaries,
                 Map<String,CommonCertifiedPartitionRuntime> replicas)throws Exception{
        CyclicBarrier ready=new CyclicBarrier(ids.length,()->start=System.nanoTime());
        ExecutorService pool=Executors.newFixedThreadPool(ids.length+1);
        CompletionService<Void> tasks=new ExecutorCompletionService<>(pool);
        try{
            for(int i=0;i<ids.length;i++){
                final int k=i;
                tasks.submit(()->{lane(k,ready,writers.get(ids[k]));return null;});
            }
            tasks.submit(()->{
                while(start==0){
                    LockSupport.parkNanos(100000L);
                    if(Thread.interrupted())throw new InterruptedException();
                }
                for(int i=0;i<count;i++){
                    long due=start+1000000000L*i/rate,wait;
                    while((wait=due-System.nanoTime())>0){
                        LockSupport.parkNanos(wait);
                        if(Thread.interrupted())throw new InterruptedException();
                    }
                    queues.get(2*(i%pairs)).add(new Request(i,due));
                }
                return null;
            });
            for(int i=0;i<=ids.length;i++)tasks.take().get();
            long end=start,window=1000000000L*count/rate;
            int inside=0;
            for(int i=0;i<count;i++){
                long ack=completed[i];
                check(ack!=0 && ack>=start+1000000000L*i/rate);
                end=Math.max(end,ack);
                if(ack-start<=window)inside++;
                completed[i]=ack-start-1000000000L*i/rate;
                long accounted=0;
                for(int j=0;j<ROUTE.length;j++){
                    check(waiting[j][i]>=0 && processing[j][i]>0);
                    accounted+=waiting[j][i]+processing[j][i];
                }
                check(accounted==completed[i]);
            }
            for(int i=0;i<ids.length;i++){
                String id=ids[i];
                long head=warm+count/pairs*WRITES[i%2];
                check(queues.get(i).isEmpty() && writers.get(id).withCertifiedSnapshot((p,e,s)->s)==head);
                CommonCertifiedPartitionRuntime a=primaries.get(id),b=replicas.get(id);
                check(a.forcedSequence()==head && b.forcedSequence()==head);
                DurableWalCommitQuorum.Certificate left=a.requireAuthenticatedPhysicalCommitHead();
                DurableWalCommitQuorum.Certificate right=b.requireAuthenticatedPhysicalCommitHead();
                check(left.committedSequence==head && right.committedSequence==head &&
                        left.commitPrefixSha256.equals(right.commitPrefixSha256));
            }
            long drained=System.nanoTime();
            int[] totals=new int[2];
            for(int i=0;i<ids.length;i++)totals[i%2]+=commits[i];
            for(int j=0;j<ROUTE.length;j++){
                long[] q=waiting[j],p=processing[j];
                Arrays.sort(q);Arrays.sort(p);
                System.out.printf(Locale.ROOT,
                        "step=%d lane=%d queue_p50_ms=%.3f queue_p99_ms=%.3f commit_p50_ms=%.3f commit_p99_ms=%.3f%n",
                        j+1,ROUTE[j],q[(count-1)/2]/1e6,q[(count*99-1)/100]/1e6,
                        p[(count-1)/2]/1e6,p[(count*99-1)/100]/1e6);
            }
            Arrays.sort(completed);
            System.out.printf(Locale.ROOT,
                    "chain mode=%s cap=%d requests=%d rate=%d completed_in_window=%d requests_per_s=%.2f "+
                    "p50_ms=%.3f p95_ms=%.3f p99_ms=%.3f max_ms=%.3f commits_first=%d commits_second=%d "+
                    "final_verification_ms=%.3f pairs=%d%n",async?"async":"strict",cap,count,rate,inside,1e9*count/(end-start),
                    completed[(count-1)/2]/1e6,completed[(count*95-1)/100]/1e6,completed[(count*99-1)/100]/1e6,
                    completed[count-1]/1e6,totals[0],totals[1],(drained-end)/1e6,pairs);
        }finally{
            pool.shutdownNow();
            if(!pool.awaitTermination(30,TimeUnit.SECONDS))throw new IllegalStateException("chain workers still active");
        }
    }
}

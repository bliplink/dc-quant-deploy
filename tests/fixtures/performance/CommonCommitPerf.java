package com.app.common.replication;
import java.util.*;
import java.nio.file.*;
import java.nio.ByteBuffer;
import java.io.IOException;
import java.security.*;
import java.security.spec.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.*;
import org.junit.rules.TemporaryFolder;
/** One JVM, real TCP and two local WALs. Static test grants only.
 * No service traffic, controller, failover or end-to-end trade claims.
 * Paced latency includes queueing from the scheduled arrival time.
 */
public final class CommonCommitPerf {
    private static final String A="CommonHaDemoA", B="CommonHaDemoB";
    private static final class Keys {
        final PrivateKey a,b;
        final DurableWalCommitQuorum.Membership m;
        Keys(Path root)throws Exception {
            KeyFactory k=KeyFactory.getInstance("RSA");
            a=k.generatePrivate(new PKCS8EncodedKeySpec(Files.readAllBytes(root.resolve("a/node.pk8"))));
            b=k.generatePrivate(new PKCS8EncodedKeySpec(Files.readAllBytes(root.resolve("b/node.pk8"))));
            PublicKey pubA=k.generatePublic(new X509EncodedKeySpec(Files.readAllBytes(root.resolve("public/CommonHaDemoA.pub.der"))));
            PublicKey pubB=k.generatePublic(new X509EncodedKeySpec(Files.readAllBytes(root.resolve("public/CommonHaDemoB.pub.der"))));
            m=new DurableWalCommitQuorum.Membership("CommonHaDemo","P090",A,1,1,
                    Arrays.asList(new DurableWalCommitQuorum.Member(A,"demo-mac-a-jvm",pubA),
                                  new DurableWalCommitQuorum.Member(B,"demo-mac-b-jvm",pubB)));
        }
    }
    private Keys keys()throws Exception {
        String root=System.getProperty("otc.demo.existing.keys");
        return new Keys(Paths.get(root));
    }
    private CommonCertifiedPartitionRuntime.CurrentGrant authority(boolean primary,AtomicBoolean revoked){
        return new CommonCertifiedPartitionRuntime.CurrentGrant(){
            @Override public void primary() throws IOException {
                if(!primary || revoked.get())throw new IOException("test cached Primary ZK permit revoked");
            }
            @Override public void replica() throws IOException {
                if(primary || revoked.get())throw new IOException("test cached Replica ZK permit revoked");
            }
        };
    }

    public static void main(String[] args)throws Exception{
        for(String arg:args) new CommonCommitPerf().run(Integer.parseInt(arg));
    }
    void run(int batch)throws Exception{
        if(batch< -8 || batch>DurableWalGroupCommit.MAX_BATCH)
            throw new IllegalArgumentException("Use 0 for individual async, -2..-8 for async groups, 1..64 for strict");
        TemporaryFolder folder=new TemporaryFolder();folder.create();
        try{ measure(folder.getRoot().toPath(),batch); }finally{folder.delete();}
    }
    interface LocalBatch {
        long submit(CertifiedBusinessCommandRegistry registry,String id,int size,long previous,
                int bytes,CertifiedBusinessCommandBoundary.BatchCommandEncoder staged,CommonCommitPerf run)throws Exception;
    }
    private LocalBatch localBatch;
    private final boolean chain=Boolean.getBoolean("dependencyChain");
    private int bytesFor(String id){
        return chain?((id.charAt(3)-'0')%2==0?1660:7250):payloadBytes;
    }
    byte[] payload(String id,long seq){
        // Leave the low seven bytes for the local sequence. A misplaced
        // frame with the same sequence on a different lane must not pass.
        return ByteBuffer.allocate(bytesFor(id)).putLong(seq).put(0,(byte)id.charAt(3)).array();
    }
    static void check(boolean ok){if(!ok)throw new AssertionError();}
    private static final class Resources implements AutoCloseable {
        final Deque<AutoCloseable> owned=new ArrayDeque<>();
        <T extends AutoCloseable> T add(T item){owned.push(item);return item;}
        @Override public void close()throws Exception{
            Exception first=null;
            while(!owned.isEmpty()){
                try{owned.pop().close();}
                catch(Exception e){if(first==null)first=e;else first.addSuppressed(e);}
            }
            if(first!=null)throw first;
        }
    }

    private static final class Result {
        int commits,peak,inWindow;
        long end,synced;
    }

    private final int count=Integer.getInteger("count",5000),warm=Integer.getInteger("warm",400);
    private final int rate=Integer.getInteger("rate",1000),partitions=Integer.getInteger("partitions",1);
    private final int batchWaitUs=Integer.getInteger("batchWaitUs",0);
    private final int payloadBytes=Integer.getInteger("bytes",1024);
    private long[] elapsed,queue,service;
    // Diagnostic only. Sample our own long-running calls, never another JVM.
    // Reproduce a lagging projection on the same serialized partition.
    // The scheduled arrival clock continues while each read holds the lane.
    private final boolean delayedReads=Boolean.getBoolean("delayedReads");
    private final boolean trace=Boolean.getBoolean("traceStalls");
    private static final class Lane {
        volatile long began;
        volatile Thread thread;
    }
    private final Lane[] lanes=new Lane[partitions>0 && partitions<=8?partitions:0];
    private final Map<String,Integer> stalls=new TreeMap<>();
    // Optional strict-mode timings in a single JVM. Each lane has one
    // in-flight transaction. No clock crossing or timestamp on the wire.
    private static final class StrictPhases implements ReplicationTransport,ReplicationControlHandler {
        private static final String[] names={"primary_prepare","request","replica","response","primary_finish"};
        private static final class Span {
            volatile long start,sent,arrived,replied,received;
            long startCpu,prepareCpu;
            volatile long replicaCpu;
            volatile Thread handler;
        }
        private final Map<String,Span> spans=new HashMap<>();
        private final ReplicationTransport tcp;
        private final ReplicationControlHandler server;
        private final java.lang.management.ThreadMXBean cpu=java.lang.management.ManagementFactory.getThreadMXBean();
        private final long[][] samples;
        private final long[][] cpuSamples;
        private final AtomicInteger cursor=new AtomicInteger();
        StrictPhases(Set<String> ids,ReplicationTransport tcp,ReplicationControlHandler server,int max){
            for(String id:ids)spans.put(id,new Span());
            check(cpu.isCurrentThreadCpuTimeSupported() && cpu.isThreadCpuTimeEnabled());
            cpuSamples=new long[2][max];
            this.tcp=tcp;this.server=server;samples=new long[names.length][max];
        }
        public CompletableFuture<ReplicationAck> replicate(ReplicationEndpoint endpoint,ReplicationBatch batch){
            return tcp.replicate(endpoint,batch);
        }
        public CompletableFuture<ReplicationControlResponse> control(ReplicationEndpoint endpoint,
                ReplicationControlRequest request){
            Span span=spans.get(request.getPartitionId());
            check(DurableWalCumulativeCommitProtocol.OPERATION.equals(request.getOperation()));
            if(span.start==0)return tcp.control(endpoint,request);
            check(span.sent==0);
            span.prepareCpu=cpu.getCurrentThreadCpuTime()-span.startCpu;
            span.sent=System.nanoTime();
            return tcp.control(endpoint,request).thenApply(response->{
                span.received=System.nanoTime();
                return response;
            });
        }
        public ReplicationControlResponse handle(ReplicationControlRequest request){
            Span span=spans.get(request.getPartitionId());
            if(span.start==0)return server.handle(request);
            check(span.arrived==0);
            span.handler=Thread.currentThread();
            span.arrived=System.nanoTime();
            long beforeCpu=cpu.getCurrentThreadCpuTime();
            ReplicationControlResponse response=server.handle(request);
            span.replicaCpu=cpu.getCurrentThreadCpuTime()-beforeCpu;
            span.replied=System.nanoTime();
            return response;
        }
        public void close(){ /* resources owns the underlying transport */ }
        void start(String id,long start){
            Span span=spans.get(id);
            span.sent=span.arrived=span.replied=span.received=0;
            span.startCpu=cpu.getCurrentThreadCpuTime();
            span.start=start;
        }
        void end(String id,long finish){
            Span span=spans.get(id);
            long[] marks={span.start,span.sent,span.arrived,span.replied,span.received,finish};
            int i=cursor.getAndIncrement();
            cpuSamples[0][i]=span.prepareCpu;
            cpuSamples[1][i]=span.replicaCpu;
            for(int k=0;k<names.length;k++){
                check(marks[k+1]!=0 && marks[k+1]>=marks[k]);
                samples[k][i]=marks[k+1]-marks[k];
            }
            span.start=0;
        }
        // Sample the actual Netty handler while this request is in service.
        // Never charge time spent waiting for the reply to a particular syscall.
        void sampleReplica(Map<String,Integer> stalls){
            for(Span span:spans.values()){
                long before=span.arrived;
                if(before==0 || span.start==0 || span.replied!=0 || System.nanoTime()-before<5000000L)continue;
                StackTraceElement[] frames=span.handler.getStackTrace();
                if(before!=span.arrived || span.replied!=0 || span.start==0 || frames.length==0)continue;
                String caller="other";
                for(StackTraceElement f:frames)if(f.getClassName().startsWith("com.app.common.replication.")){
                    caller=f.getClassName().substring(f.getClassName().lastIndexOf('.')+1)+"."+f.getMethodName();
                    break;
                }
                stalls.merge("strict-replica "+frames[0].getClassName()+"."+frames[0].getMethodName()+" / "+caller,1,Integer::sum);
            }
        }
        void report(int commits){
            check(cursor.get()==commits);
            // Only these spans begin and end on the same request thread.
            // Wall time minus CPU includes scheduling and locks as well as I/O.
            for(int k=0;k<cpuSamples.length;k++){
                long[] values=cpuSamples[k];
                long total=0,wall=0;
                for(int i=0;i<commits;i++){
                    check(values[i]>=0);
                    total+=values[i];wall+=samples[2*k][i];
                }
                Arrays.sort(values,0,commits);
                System.out.printf(Locale.ROOT,"cpu_phase=%s thread_cpu_pct=%.2f cpu_p50_ms=%.3f cpu_p99_ms=%.3f%n",
                        names[2*k],100.0*total/wall,values[(commits-1)/2]/1e6,values[(commits*99-1)/100]/1e6);
            }
            int[] dominant=new int[names.length];
            for(int i=0;i<commits;i++){
                long total=0;int slow=0;
                for(int k=0;k<names.length;k++){
                    total+=samples[k][i];
                    if(samples[k][i]>samples[slow][i])slow=k;
                }
                if(total>20000000L)dominant[slow]++;
            }
            for(int k=0;k<names.length;k++){
                long[] values=samples[k];
                Arrays.sort(values,0,commits);
                System.out.printf(Locale.ROOT,"phase=%s commits=%d p50_ms=%.3f p99_ms=%.3f max_ms=%.3f dominant_over_20ms=%d%n",
                        names[k],commits,values[(commits-1)/2]/1e6,values[(commits*99-1)/100]/1e6,
                        values[commits-1]/1e6,dominant[k]);
            }
        }
    }
    private StrictPhases phases;
    private void sample(){
        if(phases!=null)phases.sampleReplica(stalls);
        for(Lane lane:lanes){
            long before=lane.began;
            if(before==0 || System.nanoTime()-before<5000000L)continue;
            StackTraceElement[] frames=lane.thread.getStackTrace();
            if(lane.began!=before || frames.length==0)continue;
            String top=frames[0].getClassName()+"."+frames[0].getMethodName();
            String caller="";
            for(StackTraceElement f:frames)if(f.getClassName().startsWith("com.app.common.replication.")){
                caller=f.getClassName().substring(f.getClassName().lastIndexOf('.')+1)+"."+f.getMethodName();
                break;
            }
            stalls.merge(top+" / "+caller,1,Integer::sum);
            // Only a single lane makes this worker-to-writer attribution unambiguous.
            if(partitions==1 && top.equals("java.lang.Object.wait") &&
                    caller.endsWith(".commitAsyncBatchThenApply")){
                Thread.getAllStackTraces().forEach((worker,stack)->{
                    if(!worker.getName().equals("common-certified-async-replication") || stack.length==0)return;
                    for(StackTraceElement f:stack)if(f.getClassName().startsWith("com.app.common.replication.")){
                        String where=f.getClassName().substring(f.getClassName().lastIndexOf('.')+1);
                        stalls.merge("peer "+stack[0].getMethodName()+" / "+where+"."+f.getMethodName(),1,Integer::sum);
                        break;
                    }
                });
            }
        }
    }
    private volatile long start;

    private void measure(Path root,int mode)throws Exception{
        if(count<1 || count>1000000 || warm<0 || warm>100000 || rate<0 || rate>1000000 ||
                partitions<1 || partitions>8 || count%partitions!=0 ||
                batchWaitUs<0 || batchWaitUs>8000 || (batchWaitUs!=0 && rate==0) ||
                payloadBytes<8 || payloadBytes>65536)
            throw new IllegalArgumentException("invalid count, warm, partitions, bytes, rate or batch wait");
        if(delayedReads && (warm<512 || count/partitions<=192))
            throw new IllegalArgumentException("delayed reads require 512 warm records and >192 measured per lane");
        if(chain && (partitions%2!=0 || rate==0 || delayedReads || trace || batchWaitUs!=0 || count>100000))
            throw new IllegalArgumentException("chain requires pairs of lanes, paced load, <=100000 requests, no optional stalls or delays");
        elapsed=new long[count];queue=new long[count];service=new long[count];
        for(int i=0;i<partitions;i++)lanes[i]=new Lane();
        boolean async=mode<=0;
        int cap=Math.max(1,Math.abs(mode));
        if(async && cap>1){
            // Load once, outside timing. A pre-trial JAR can still serve as a control.
            localBatch=(LocalBatch)Class.forName("com.app.common.replication.CommonLocalBatchPerf").newInstance();
        }
        Keys key=keys();
        AtomicBoolean revoked=new AtomicBoolean();
        Map<String,DurableWalCommitQuorum.Membership> members=new LinkedHashMap<>();
        for(int i=0;i<partitions;i++){
            String id="P0"+(90+i);
            members.put(id,new DurableWalCommitQuorum.Membership(key.m.service,id,A,1,1,
                    new ArrayList<>(key.m.members.values())));
        }
        DurableWalCertificateCustody.Authority epoch=m->{
            if(!members.get(m.partition).digest.equals(m.digest))throw new IOException("wrong Common membership");
        };
        try(Resources resources=new Resources()){
            DirectNettyReplicationTransport tcp=resources.add(new DirectNettyReplicationTransport(5000,
                    DirectNettyReplicationServer.DEFAULT_MAX_FRAME_BYTES));
            Map<String,CommonCertifiedPartitionRuntime> replicas=new LinkedHashMap<>();
            for(DurableWalCommitQuorum.Membership m:members.values()){
                replicas.put(m.partition,resources.add(new CommonCertifiedPartitionRuntime(root,
                        m,B,key.b,false,authority(false,revoked),epoch,null,null,5000)));
            }
            CommonCertifiedNodeNettyDispatcher shared=new CommonCertifiedNodeNettyDispatcher(replicas);
            if(Boolean.getBoolean("strictPhases") && !async && !chain)
                phases=new StrictPhases(members.keySet(),tcp,shared,count);
            DirectNettyReplicationServer server=resources.add(new DirectNettyReplicationServer(
                    "127.0.0.1",0,shared,phases==null?shared:phases));
            server.start();
            Map<String,ReplicationEndpoint> peers=Collections.singletonMap(B,
                    new ReplicationEndpoint(B,"127.0.0.1",server.getBoundPort()));
            Map<String,CommonCertifiedPartitionRuntime> primaries=new LinkedHashMap<>();
            Map<String,CertifiedBusinessCommandBoundary> writers=new LinkedHashMap<>();
            for(DurableWalCommitQuorum.Membership m:members.values()){
                CommonCertifiedPartitionRuntime primary=resources.add(new CommonCertifiedPartitionRuntime(root,
                        m,A,key.a,true,authority(true,revoked),epoch,phases==null?tcp:phases,peers,5000));
                primaries.put(m.partition,primary);
                writers.put(m.partition,primary.requireCertifiedPrimaryWriter());
            }
            CertifiedBusinessCommandRegistry registry=new CertifiedBusinessCommandRegistry(writers);
            registry.bindClientAckPolicy(async?DurableWalAckPolicy.LOCAL_DURABLE_ASYNC:DurableWalAckPolicy.STRICT_QUORUM);
            if(chain){
                new CommonDependencyPerf(this,registry,writers.keySet(),count,rate,warm,cap,async)
                        .measure(writers,primaries,replicas);
                return;
            }
            CyclicBarrier ready=new CyclicBarrier(partitions,()->start=System.nanoTime());
            ExecutorService workers=Executors.newFixedThreadPool(partitions);
            List<Future<Result>> results=new ArrayList<>();
            ScheduledExecutorService sampler=trace?Executors.newSingleThreadScheduledExecutor():null;
            try{
                if(trace)sampler.scheduleWithFixedDelay(this::sample,5,5,TimeUnit.MILLISECONDS);
                for(String id:writers.keySet()){
                    int lane=results.size();
                    results.add(workers.submit(()->runLane(registry,writers.get(id),id,lane,async,cap,ready)));
                }
                long end=0,synced=0;
                int commits=0,peak=0,inWindow=0;
                for(Future<Result> future:results){
                    Result r=future.get();
                    end=Math.max(end,r.end);synced=Math.max(synced,r.synced);
                    commits+=r.commits;peak=Math.max(peak,r.peak);inWindow+=r.inWindow;
                }
                long seq=warm+count/partitions;
                for(String id:writers.keySet()){
                    CommonCertifiedPartitionRuntime primary=primaries.get(id),replica=replicas.get(id);
                    check(primary.forcedSequence()==seq && replica.forcedSequence()==seq);
                    DurableWalCommitQuorum.Certificate left=primary.requireAuthenticatedPhysicalCommitHead();
                    DurableWalCommitQuorum.Certificate right=replica.requireAuthenticatedPhysicalCommitHead();
                    check(left.committedSequence==seq && right.committedSequence==seq &&
                            left.commitPrefixSha256.equals(right.commitPrefixSha256));
                }
                if(trace){
                    sampler.shutdownNow();
                    if(!sampler.awaitTermination(10,TimeUnit.SECONDS))throw new IOException("sampler did not stop");
                    stalls.forEach((k,v)->System.out.println("slow_call_samples="+v+" "+k));
                }
                if(phases!=null)phases.report(commits);
                Arrays.sort(elapsed);Arrays.sort(queue);Arrays.sort(service);
                System.out.printf(Locale.ROOT,"%s cap=%d partitions=%d bytes=%d rate=%d commands=%d commits=%d commands/s=%.1f " +
                        "p50_ms=%.3f p95_ms=%.3f p99_ms=%.3f max_ms=%.3f peak_due_per_lane=%d completed_in_window=%d " +
                        "replica_drain_ms=%.3f synced_per_s=%.1f seq_per_lane=%d queue_p99_ms=%.3f service_p99_ms=%.3f service_max_ms=%.3f batch_wait_us=%d%n",
                        async?"async":"strict",cap,partitions,payloadBytes,rate,count,commits,1e9*count/(end-start),
                        elapsed[(count-1)/2]/1e6,elapsed[(count*95-1)/100]/1e6,elapsed[(count*99-1)/100]/1e6,
                        elapsed[count-1]/1e6,peak,inWindow,(synced-end)/1e6,1e9*count/(synced-start),seq,
                        queue[(count*99-1)/100]/1e6,service[(count*99-1)/100]/1e6,service[count-1]/1e6,batchWaitUs);
            }finally{
                if(trace)sampler.shutdownNow();
                workers.shutdownNow();
                if(!workers.awaitTermination(30,TimeUnit.SECONDS))throw new IOException("benchmark worker did not stop");
            }
        }
    }

    private Result runLane(CertifiedBusinessCommandRegistry registry,CertifiedBusinessCommandBoundary writer,
            String id,int lane,boolean async,int cap,CyclicBarrier ready)throws Exception{
        long seq=0;
        for(int i=0;i<warm;i++)seq=commit(registry,id,async,1,seq);
        check(writer.withCertifiedSnapshot((p,e,s)->s)==seq);
        Result result=new Result();
        int done=0,requests=count/partitions;
        long window=rate==0?0:count*1000000000L/rate;
        Lane current=lanes[lane];current.thread=Thread.currentThread();
        ready.await(120,TimeUnit.SECONDS);
        long[] reads=delayedReads?new long[requests/128]:null;
        int polls=0;
        while(done<requests){
            if(delayedReads &&done>=(polls+1)*128){
                long before=System.nanoTime();
                // Never read the unreplicated suffix. The bounded async backlog
                // is shorter than the 512-record lag used here.
                long after=seq-512;
                CertifiedBusinessCommandBoundary.CommittedWindow page=
                        registry.readCertifiedCommittedWindow(id,after,16);
                reads[polls++]=System.nanoTime()-before;
                check(page.partition.equals(id) && page.epoch==1 && page.frames.size()==16
                        && page.committedHead>=after+16 && page.committedHead<=seq);
                for(int j=0;j<16;j++){
                    CertifiedBusinessCommandBoundary.CommittedFrame frame=page.frames.get(j);
                    check(frame.epoch==1 && frame.sequence==after+j+1 &&
                            Arrays.equals(frame.bytes(),payload(id,after+j+1)));
                }
            }
            long now=System.nanoTime();
            int available=requests-done;
            int first=done*partitions+lane;
            if(rate>0){
                long due=first*1000000000L/rate;
                // Independent paced trial only. Charge the full wait to each
                // command from its original scheduled arrival. Never wait
                // past a full batch; a partially filled last batch times out.
                if(batchWaitUs>0 && cap>1){
                    long deadline=due+1000L*batchWaitUs;
                    if(requests-done>=cap)
                        deadline=Math.min(deadline,(first+(cap-1)*partitions)*1000000000L/rate);
                    due=deadline;
                }
                while(now-start<due){
                    java.util.concurrent.locks.LockSupport.parkNanos(due-(now-start));
                    if(Thread.interrupted())throw new InterruptedException();
                    now=System.nanoTime();
                }
                // Count only arrivals already due on this lane at the end of the wait.
                long last=((now-start+1)*rate-1)/1000000000L;
                available=(int)Math.min(requests-done,1+(last-first)/partitions);
                result.peak=Math.max(result.peak,available);
            }
            int size=Math.min(cap,available);
            check(size>=1);
            if(phases!=null)phases.start(id,now);
            if(trace)current.began=now;
            seq=commit(registry,id,async,size,seq);
            long finish=System.nanoTime();
            if(trace)current.began=0;
            if(phases!=null)phases.end(id,finish);
            for(int j=0;j<size;j++){
                int index=first+j*partitions;
                long due=rate==0?now:start+index*1000000000L/rate;
                elapsed[index]=finish-due;
                queue[index]=now-due;
                service[index]=finish-now;
                check(elapsed[index]>=0);
            }
            done+=size;result.commits++;
            if(rate==0 || finish-start<=window)result.inWindow=done;
        }
        result.end=System.nanoTime();
        check(writer.withCertifiedSnapshot((p,e,s)->s)==seq);
        result.synced=System.nanoTime();
        if(delayedReads){
            check(polls>0);
            Arrays.sort(reads,0,polls);
            System.out.printf(Locale.ROOT,"lag_reader=%s polls=%d lag=512 frames=16 p50_ms=%.3f p99_ms=%.3f max_ms=%.3f%n",
                    id,polls,reads[(polls-1)/2]/1e6,reads[(polls*99-1)/100]/1e6,reads[polls-1]/1e6);
        }
        return result;
    }

    long commit(CertifiedBusinessCommandRegistry registry,String id,boolean async,int size,long previous)throws Exception {
        if(size==1)return registry.commitThenApplyCertified(id,(p,e,s)->payload(id,s),(bytes,r)->{
            check(id.equals(r.partition) && r.epoch==1 && r.quorumDurable!=async && r.rpoRisk==async && r.sequence==previous+1);
            check(Arrays.equals(bytes,payload(id,r.sequence)));
            return r.sequence;
        });
        CertifiedBusinessCommandBoundary.BatchCommandEncoder staged=(p,e,s)->{
            List<byte[]> frames=new ArrayList<>(size);
            for(int j=0;j<size;j++)frames.add(payload(id,s+j));
            return frames;
        };
        if(async)return localBatch.submit(registry,id,size,previous,bytesFor(id)*size,staged,this);
        return registry.commitBatchThenApply(id,staged,(bytes,rs)->{
            check(rs.size()==size && bytes.size()==size);
            for(int j=0;j<size;j++){
                long seq=previous+j+1;
                DurableWalCommitAckGate.Confirmed r=rs.get(j);
                check(id.equals(r.partition) && r.epoch==1 && "QUORUM_DURABLE".equals(r.durability)
                        && r.sequence==seq && Arrays.equals(bytes.get(j),payload(id,seq)));
            }
            return rs.get(size-1).sequence;
        });
    }
}

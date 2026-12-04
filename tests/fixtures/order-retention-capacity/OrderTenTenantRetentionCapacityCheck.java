package com.app.dc.service.state;
import java.util.*;import java.lang.reflect.*;import com.alibaba.fastjson2.JSON;
/** Offline capacity check against exported production classes; no Common grant or business ACK. */
public final class OrderTenTenantRetentionCapacityCheck {
 static volatile Object retainedCapacityState;
 static final String[] PARTS={"P000","P001","P002","P003","P004","P005","P006","P007","P008","P009"};
 static class Routing extends OrderPartitionRuntime {
  public boolean isEnabled(){return true;}
  public String partitionId(String l,String m,String s){return PARTS[l.charAt(5)-'0'];}
 }
 static void field(Object bean,String name,Object value)throws Exception {Field f=bean.getClass().getDeclaredField(name);
 f.setAccessible(true);
 f.set(bean,value);
 }
 static OrderClientIdempotencyRegistry registry(int limit)throws Exception {
  OrderClientIdempotencyRegistry r=new OrderClientIdempotencyRegistry();
  field(r,"runtime",new Routing());
  field(r,"maxTerminalEntries",limit);
  return r;
 }
 static void admission(OrderClientIdempotencyRegistry r,boolean allowed)throws Exception {
  Method m=r.getClass().getDeclaredMethod("requireAdmissionCapacity");m.setAccessible(true);
  try {m.invoke(r);if(!allowed)throw new AssertionError("Capacity did not reject");}
  catch(InvocationTargetException e){if(allowed||!(e.getCause() instanceof OrderClientIdempotencyRegistry.NewAdmissionException))throw e;
  }
 }
 static String hash(String value){try{byte[] digest=java.security.MessageDigest.getInstance("SHA-256").digest(value.getBytes(java.nio.charset.StandardCharsets.UTF_8));
 char[] out=new char[64];
 String hex="0123456789abcdef";
 for(int i=0;i<digest.length;i++){out[2*i]=hex.charAt((digest[i]>>>4)&15);
 out[2*i+1]=hex.charAt(digest[i]&15);
 }return new String(out);
 }catch(Exception e){throw new IllegalStateException(e);
 }}
 static OrderClientReservationSnapshot row(int part,int i,long now){
  String token=Long.toHexString(0x1000000000000000L+i+100000L*part);
  OrderClientReservationSnapshot r=new OrderClientReservationSnapshot();
  r.setPartitionId(PARTS[part]);
  r.setLocation("T0000"+part);
  r.setMarketIndicator("TRADE");
  r.setSecurityId("BTCUSDT");
  r.setUserId("maker-capacity");
  r.setClientOrderId("CAPACITY_"+hash("C"+token).substring(0,40));
  r.setOrderId("O_"+hash("O"+token).substring(0,32));
  r.setRequestHash(hash("R"+token));
  r.setDemo("true");
  r.setCreatedAt(now-23L*3600000-1000);
  r.setTerminalAt(now-23L*3600000);
  r.setTerminal(true);
  return r;
 }
 public static void main(String[] ignored)throws Exception {
  int limit=1000000,per=100000;long now=System.currentTimeMillis(),start=System.nanoTime();
  long generationNanos=0,installationNanos=0;
  OrderClientIdempotencyRegistry r=registry(limit);
  for(int p=0;p<10;p++){
   long phase=System.nanoTime();
   List<OrderClientReservationSnapshot> batch=new ArrayList<>(per);
   for(int i=0;i<per;i++)batch.add(row(p,i,now));
   generationNanos+=System.nanoTime()-phase;phase=System.nanoTime();
   r.restorePartition(PARTS[p],batch);
   installationNanos+=System.nanoTime()-phase;
   if(p==2){field(r,"maxTerminalEntries",200000);
   admission(r,false);
   field(r,"maxTerminalEntries",limit);
   admission(r,true);
   System.out.println("OLD_NODE_CAP_REJECTS_300000_REPLAYED_ROWS_NEW_CAP_ACCEPTS");
   }
  }
  admission(r,false);
  if(!r.dueExpiry(now).isEmpty())throw new AssertionError("23-hour records became eligible for expiry");
  Field entries=r.getClass().getDeclaredField("entries");
  entries.setAccessible(true);
  if(((Map<?,?>)entries.get(r)).size()!=limit)throw new AssertionError("Entries were evicted");
  long roundTripStart=System.nanoTime();
  for(int part:new int[]{0,9}){
   List<OrderClientReservationSnapshot> selected=r.snapshotPartition(PARTS[part]);
   if(selected.size()!=per)throw new AssertionError("Cross-partition loss");
   OrderPartitionSnapshot image=new OrderPartitionSnapshot();
   image.setPartitionId(PARTS[part]);
   image.setSnapshotId("PRIVATE_CAPACITY_ONLY");
   image.setEpoch(2);
   image.setSnapshotSeq(1);
   image.setCommittedStateEpoch(2);
   image.setCommittedStateSeq(1);
   image.setCreatedAt(now);
   image.setClientOrderReservations(selected);
   byte[] plain=JSON.toJSONBytes(image),wire=OrderSnapshotWireFormat.encode(plain,67108864);
   OrderPartitionSnapshot reopened=JSON.parseObject(OrderSnapshotWireFormat.decode(wire),OrderPartitionSnapshot.class);
   OrderClientIdempotencyRegistry copy=registry(limit);
   copy.restorePartition(PARTS[part],reopened.getClientOrderReservations());
   List<OrderClientReservationSnapshot> result=copy.snapshotPartition(PARTS[part]);
   if(result.size()!=per)throw new AssertionError("Snapshot round trip changed retained count");
   // Same complete JSON-value comparison, bounded to one pair of rows. Two
   // giant UTF-16 list strings add unrelated verifier memory to the workload.
   for(int i=0;i<per;i++)if(!Arrays.equals(JSON.toJSONBytes(selected.get(i)),JSON.toJSONBytes(result.get(i))))
    throw new AssertionError("Snapshot round trip changed retained identity at row "+i);
   System.out.println("PARTITION_SNAPSHOT_PASS partition="+PARTS[part]+" entries="+per+" plainBytes="+plain.length+" wireBytes="+wire.length);
  }
  retainedCapacityState=r; // Keep the full workload live across the retained-heap sample.
  System.out.println("phaseGenerationMs="+generationNanos/1000000+" phaseInstallMs="+installationNanos/1000000+" phaseWireRoundTripMs="+(System.nanoTime()-roundTripStart)/1000000);
  System.gc();Thread.sleep(100);
  if(((Map<?,?>)entries.get(r)).size()!=limit)throw new AssertionError("Capacity sample lost its live workload");
  System.out.println("scope=OFFLINE_SYNTHETIC_TEN_PARTITION_CAPACITY_ONLY_NO_CLUSTER_AUTHORITY_OR_ACK");
  System.out.println("rows="+limit+" oldestHours=23 noEarlyExpiry=true noEviction=true maxHeapBytes="+Runtime.getRuntime().maxMemory()+" retainedHeapBytes="+(Runtime.getRuntime().totalMemory()-Runtime.getRuntime().freeMemory())+" elapsedMs="+(System.nanoTime()-start)/1000000);
  retainedCapacityState=null;
 }
}

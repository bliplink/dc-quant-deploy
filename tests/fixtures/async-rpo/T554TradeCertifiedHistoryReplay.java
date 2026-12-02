package com.app.dc.service.state;

import com.alibaba.fastjson2.JSON;
import com.app.dc.fix.message.ExecutionReport;
import com.app.dc.service.balance.AccountBalance;
import com.app.dc.service.data.AccountConfig;
import com.app.dc.service.data.SetParas;
import com.app.dc.service.order.ExecutionDeduplicator;
import com.app.dc.service.position.Position;
import java.io.*;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.security.MessageDigest;
import java.util.*;
import java.util.zip.GZIPInputStream;

/** Offline business comparison only; never installs live state or grants READY.
 * Inputs must be separately authenticated with Common's existing live reader.
 * Compares full original history with original checkpoint + its certified tail.
 */
public final class T554TradeCertifiedHistoryReplay {
    static final String SEP="\u001f";
    static final class State implements AutoCloseable {
        final ExecutionDeduplicator dedupe=new ExecutionDeduplicator();
        final TreeMap<String,Object> entities=new TreeMap<>();
        void entity(String type,Object value,String... fields)throws Exception {
            StringBuilder key=new StringBuilder(type);
            for(String field:fields)key.append(SEP).append(value.getClass().getMethod("get"+field).invoke(value));
            normalize(value);entities.put(key.toString(),value);
        }
        void restore(TradePartitionSnapshot image,String location)throws Exception {
            dedupe.restore(location,image.getExecutionDedupe());
            for(AccountBalance b:image.getBalances())entity("ACCOUNT_BALANCE",b,"Location","UserID");
            for(Position p:image.getPositions())entity("POSITION",p,"Location","UserID","SecurityID");
            for(AccountConfig c:image.getAccountConfigs())entity("ACCOUNT_CONFIG",c,"Location","UserID");
            for(SetParas s:image.getSymbolParas())entity("SYMBOL_PARA",s,"Location","UserID","SecurityID");
            for(ExecutionReport o:image.getOpenOrders())entity("OPEN_ORDER",o,"Location","UserID","OrderID");
        }
        void apply(TradeStateBatch batch)throws Exception {
            TradePreparedStateValidator.validate(batch);
            for(TradeStateMutation m:batch.getMutations()){
                String type=m.getEntityType();
                if("DEDUPE_RESULT".equals(type)){
                    TradeExecutionDedupeMutation d=JSON.parseObject(m.getPayload(),TradeExecutionDedupeMutation.class);
                    if(d.getExecutionKey()!=null &&!d.getExecutionKey().trim().isEmpty())
                        dedupe.markApplied(d.getExecutionKey(),d.getResult(),d.getReport());
                    if(d.getReport()!=null)dedupe.markLifecycle(d.getReport());
                    continue;
                }
                if("POSTING".equals(type))continue; // immutable financial projection, not an in-memory Trade state entity
                String key=type+SEP+m.getEntityKey();
                if("REMOVE".equals(m.getOperation())){entities.remove(key);continue;}
                Class<?> target;
                switch(type){
                    case "ACCOUNT_BALANCE":target=AccountBalance.class;break;
                    case "POSITION":target=Position.class;break;
                    case "ACCOUNT_CONFIG":target=AccountConfig.class;break;
                    case "SYMBOL_PARA":target=SetParas.class;break;
                    case "OPEN_ORDER":target=ExecutionReport.class;break;
                    default:throw new IllegalStateException("Unknown business entity");
                }
                Object value=JSON.parseObject(m.getPayload(),target);normalize(value);entities.put(key,value);
            }
        }
        public void close(){dedupe.close();}
    }
    static void normalize(Object value){
        if(value instanceof Position){
            Position p=(Position)value;
            // Same derived market-risk normalization as TradeBusinessSnapshotCapture.
            p.setPnl(BigDecimal.ZERO);p.setLongLiqPrice(BigDecimal.ZERO);p.setShortLiqPrice(BigDecimal.ZERO);
            p.setLongBankruptcyPrice(BigDecimal.ZERO);p.setShortBankruptcyPrice(BigDecimal.ZERO);
            p.setRiskValid(false);p.setRiskStatus("PENDING_RECALC");p.setRiskUpdatedAt(0L);
        }
    }
    static Object canonical(Object value){
        if(value instanceof Map){TreeMap<String,Object> out=new TreeMap<>();
            ((Map<?,?>)value).forEach((k,v)->out.put(k.toString(),canonical(v)));return out;}
        if(value instanceof List){List<Object> out=new ArrayList<>();for(Object v:(List<?>)value)out.add(canonical(v));return out;}
        if(value instanceof Number)return new BigDecimal(value.toString()).stripTrailingZeros();
        return value;
    }
    static String digest(Object value)throws Exception {
        byte[] bytes=JSON.toJSONBytes(canonical(JSON.parse(JSON.toJSONString(value))));
        StringBuilder s=new StringBuilder();for(byte b:MessageDigest.getInstance("SHA-256").digest(bytes))s.append(String.format(Locale.ROOT,"%02x",b&255));return s.toString();
    }
    static String dedupeDigest(ExecutionDeduplicator value,String tenant)throws Exception {
        ExecutionDeduplicator.Snapshot snap=value.snapshot(tenant);
        snap.getApplied().sort(Comparator.comparing(ExecutionDeduplicator.AppliedEntry::getKey));
        Collections.sort(snap.getTerminalOrders());return digest(snap);
    }
    static TradePartitionSnapshot image(Path path)throws Exception {
        return JSON.parseObject(TradeSnapshotWireFormat.decode(Files.readAllBytes(path)),TradePartitionSnapshot.class);
    }
    public static void main(String[] args)throws Exception {
        if(args.length!=5 ||!args[3].matches("[A-Z0-9]{6}"))throw new IllegalArgumentException("frames, original E1, original checkpoint, tenant, fresh output required");
        Path output=Paths.get(args[4]);if(!output.isAbsolute() ||Files.exists(output))throw new IllegalArgumentException("Fresh proof required");
        String tenant=args[3];TradePartitionSnapshot zero=image(Paths.get(args[1])),checkpoint=image(Paths.get(args[2]));
        if(zero.getEpoch()!=1 ||zero.getSnapshotSeq()!=0 ||zero.getCommittedStateSeq()!=0
                ||!zero.getExecutionDedupe().getApplied().isEmpty() ||!zero.getExecutionDedupe().getTerminalOrders().isEmpty()
                ||!zero.getBalances().isEmpty() ||!zero.getPositions().isEmpty() ||!zero.getAccountConfigs().isEmpty()
                ||!zero.getSymbolParas().isEmpty() ||!zero.getOpenOrders().isEmpty()
                ||!zero.getPartitionId().equals(checkpoint.getPartitionId()) ||checkpoint.getSnapshotSeq()!=0)
            throw new IllegalStateException("Expected the original empty E1 baseline and carried-zero checkpoint");
        Map<String,Object> proof=new LinkedHashMap<>();proof.put("scope","OFFLINE_BUSINESS_COMPARISON_NOT_HA_OR_RECOVERY_AUTHORITY");
        proof.put("partition",zero.getPartitionId());proof.put("location",tenant);proof.put("checkpoint_epoch",checkpoint.getEpoch());
        long frames=0,tail=0,lastE=0,lastS=0;boolean compared=false,prefixDedupe=false,prefixFinancial=false;
        try(State full=new State();State resumed=new State();
                DataInputStream in=new DataInputStream(new BufferedInputStream(new GZIPInputStream(Files.newInputStream(Paths.get(args[0])),65536),65536))){
            full.restore(zero,tenant);resumed.restore(checkpoint,tenant);
            if(in.readInt()!=0x54353534)throw new IOException("Wrong diagnostic format");
            while(true){
                int first=in.read();if(first==-1)break;
                long e=((long)first)<<56;for(int i=0;i<7;i++)e|=((long)in.readUnsignedByte())<<(48-8*i);
                long s=in.readLong();int size=in.readInt();if(size<=0 ||size>16777216)throw new IOException("Invalid diagnostic frame");
                byte[] bytes=new byte[size];in.readFully(bytes);
                if(e<2 ||e<lastE ||e==lastE &&s!=lastS+1 ||e>lastE &&s!=1)throw new IOException("Coordinate gap");
                TradeJournalRecord row=TradeJournalRecord.decode(new String(bytes,StandardCharsets.UTF_8));
                if(!zero.getPartitionId().equals(row.getPartitionId()) ||e!=row.getEpoch() ||s!=row.getSeq()
                        ||!"STATE_BATCH".equals(row.getEventType()))throw new IOException("Domain envelope differs from original Common coordinate");
                TradeStateBatch batch=JSON.parseObject(row.getPayload(),TradeStateBatch.class);
                if(!tenant.equals(batch.getLocation()) ||!row.getEventId().equals(batch.getRequestId()))throw new IOException("Domain identity mismatch");
                if(e>=checkpoint.getEpoch() &&!compared){
                    prefixDedupe=dedupeDigest(full.dedupe,tenant).equals(dedupeDigest(resumed.dedupe,tenant));
                    prefixFinancial=digest(full.entities).equals(digest(resumed.entities));compared=true;
                    proof.put("history_prefix_applied",full.dedupe.appliedReceiptCount());
                    proof.put("checkpoint_applied",resumed.dedupe.appliedReceiptCount());
                }
                full.apply(batch);if(e>=checkpoint.getEpoch()){resumed.apply(batch);tail++;}
                lastE=e;lastS=s;frames++;
            }
            String fullDedupe=dedupeDigest(full.dedupe,tenant),resumedDedupe=dedupeDigest(resumed.dedupe,tenant);
            String fullFinancial=digest(full.entities),resumedFinancial=digest(resumed.entities);
            boolean finalDedupe=fullDedupe.equals(resumedDedupe),finalFinancial=fullFinancial.equals(resumedFinancial);
            proof.put("frames",frames);proof.put("tail_frames",tail);proof.put("last_epoch",lastE);proof.put("last_sequence",lastS);
            proof.put("checkpoint_dedupe_matches_history",compared &&prefixDedupe);
            proof.put("checkpoint_business_entities_match_history",compared &&prefixFinancial);
            proof.put("final_dedupe_equal",finalDedupe);proof.put("final_business_entities_equal",finalFinancial);
            proof.put("applied",full.dedupe.appliedReceiptCount());proof.put("terminal",full.dedupe.terminalReceiptCount());
            proof.put("final_dedupe_sha256",fullDedupe);proof.put("final_business_entities_sha256",fullFinancial);
            boolean pass=compared &&prefixDedupe &&prefixFinancial &&finalDedupe &&finalFinancial;
            proof.put("status",pass?"PASS":"NO_GO");Files.write(output,JSON.toJSONBytes(proof),StandardOpenOption.CREATE_NEW);
            System.out.println(JSON.toJSONString(proof));if(!pass)throw new AssertionError("Original checkpoint + tail differs from certified full history");
        }
    }
}

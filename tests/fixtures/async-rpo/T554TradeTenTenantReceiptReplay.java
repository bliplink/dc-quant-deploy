package com.app.dc.service.state;

import com.alibaba.fastjson2.JSON;
import com.alibaba.fastjson2.JSONArray;
import com.alibaba.fastjson2.JSONObject;
import com.app.dc.service.order.ExecutionDeduplicator;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import java.util.zip.GZIPInputStream;

/** Original-data shared-index comparison in opposite tenant restore orders.
 * Offline only: no Common grant, live state install, ACK or source writes.
 */
public final class T554TradeTenTenantReceiptReplay {
    static void restore(ExecutionDeduplicator index,JSONObject input)throws Exception {
        String tenant=input.getString("location");
        TradePartitionSnapshot checkpoint=T554TradeCertifiedHistoryReplay.image(Paths.get(input.getString("checkpoint")));
        index.restore(tenant,checkpoint.getExecutionDedupe());
        try(DataInputStream in=new DataInputStream(new BufferedInputStream(new GZIPInputStream(
                Files.newInputStream(Paths.get(input.getString("frames"))),65536),65536))){
            if(in.readInt()!=0x54353534)throw new IOException("Wrong diagnostic format");
            while(true){
                int first=in.read();if(first==-1)break;
                long epoch=((long)first)<<56;for(int i=0;i<7;i++)epoch|=((long)in.readUnsignedByte())<<(48-8*i);
                long sequence=in.readLong();int size=in.readInt();if(size<=0 ||size>16777216)throw new IOException("Wrong frame length");
                byte[] bytes=new byte[size];in.readFully(bytes);if(epoch<checkpoint.getEpoch())continue;
                TradeJournalRecord record=TradeJournalRecord.decode(new String(bytes,StandardCharsets.UTF_8));
                if(record.getEpoch()!=epoch ||record.getSeq()!=sequence ||!checkpoint.getPartitionId().equals(record.getPartitionId())
                        ||!"STATE_BATCH".equals(record.getEventType()))throw new IOException("Original coordinate mismatch");
                TradeStateBatch batch=JSON.parseObject(record.getPayload(),TradeStateBatch.class);
                if(!tenant.equals(batch.getLocation()) ||!record.getEventId().equals(batch.getRequestId()))throw new IOException("Tenant mismatch");
                TradePreparedStateValidator.validate(batch);
                for(TradeStateMutation mutation:batch.getMutations())if("DEDUPE_RESULT".equals(mutation.getEntityType())){
                    TradeExecutionDedupeMutation d=JSON.parseObject(mutation.getPayload(),TradeExecutionDedupeMutation.class);
                    if(d.getExecutionKey()!=null &&!d.getExecutionKey().trim().isEmpty())index.markApplied(d.getExecutionKey(),d.getResult(),d.getReport());
                    if(d.getReport()!=null)index.markLifecycle(d.getReport());
                }
            }
        }
    }
    public static void main(String[] args)throws Exception {
        if(args.length!=2)throw new IllegalArgumentException("Manifest and fresh output required");
        Path output=Paths.get(args[1]);if(!output.isAbsolute() ||Files.exists(output))throw new IllegalArgumentException("Fresh output required");
        JSONArray rows=JSON.parseArray(new String(Files.readAllBytes(Paths.get(args[0])),StandardCharsets.UTF_8));
        if(rows.size()!=10)throw new IllegalArgumentException("Exactly the original ten tenants required");
        Set<String> unique=new HashSet<>();for(int i=0;i<rows.size();i++)if(!unique.add(rows.getJSONObject(i).getString("location")))throw new IllegalArgumentException("Duplicate tenant");
        try(ExecutionDeduplicator forward=new ExecutionDeduplicator();ExecutionDeduplicator reverse=new ExecutionDeduplicator()){
            for(int i=0;i<rows.size();i++)restore(forward,rows.getJSONObject(i));
            for(int i=rows.size()-1;i>=0;i--)restore(reverse,rows.getJSONObject(i));
            long expectedApplied=0,expectedTerminal=0;
            for(int i=0;i<rows.size();i++){
                JSONObject row=rows.getJSONObject(i);String tenant=row.getString("location"),expected=row.getString("expected_dedupe_sha256");
                if(!expected.equals(T554TradeCertifiedHistoryReplay.dedupeDigest(forward,tenant))
                        ||!expected.equals(T554TradeCertifiedHistoryReplay.dedupeDigest(reverse,tenant)))throw new AssertionError("Original tenant receipts differ by global restore order");
                expectedApplied+=row.getLongValue("applied");expectedTerminal+=row.getLongValue("terminal");
            }
            if(forward.appliedReceiptCount()!=expectedApplied ||reverse.appliedReceiptCount()!=expectedApplied
                    ||forward.terminalReceiptCount()!=expectedTerminal ||reverse.terminalReceiptCount()!=expectedTerminal)
                throw new AssertionError("Original committed receipts were evicted");
            Map<String,Object> proof=new LinkedHashMap<>();proof.put("scope","OFFLINE_SHARED_TRADE_INDEX_NOT_HA_OR_RECOVERY_AUTHORITY");
            proof.put("tenants",10);proof.put("opposite_restore_orders_equal",true);proof.put("all_match_original_certified_history",true);
            proof.put("applied",expectedApplied);proof.put("terminal",expectedTerminal);proof.put("status","PASS");
            Files.write(output,JSON.toJSONBytes(proof),StandardOpenOption.CREATE_NEW);System.out.println(JSON.toJSONString(proof));
        }
    }
}

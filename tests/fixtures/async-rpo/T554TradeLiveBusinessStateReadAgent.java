import java.lang.instrument.Instrumentation;
import java.nio.file.*;
import java.util.*;
import java.math.BigDecimal;
import java.security.MessageDigest;
import java.util.function.Supplier;
import com.alibaba.fastjson2.JSON;
import com.alibaba.fastjson2.JSONReader;
import com.app.dc.signal.SpringContextHolder;
import com.app.dc.service.state.TradeStateCoordinator;
import com.app.dc.service.balance.AccountBalanceFacade;
import com.app.dc.service.position.PositionFacade;
import com.app.dc.service.position.Position;
import com.app.dc.service.data.DataFacade;
import com.app.dc.service.order.OrderManager;
import com.app.dc.service.dao.MySqlDBTradeDao;

/** Read actual business state under the existing business mutex. No recovery,
 * grants, ACK, writes, transforms or fabricated snapshot/HEAD request.
 * Position normalization always acts on a detached copy, never live state.
 */
public final class T554TradeLiveBusinessStateReadAgent {
    static Object canonical(Object value){
        if(value instanceof Map){TreeMap<String,Object> out=new TreeMap<>();
            ((Map<?,?>)value).forEach((k,v)->out.put(k.toString(),canonical(v)));return out;}
        if(value instanceof List){List<Object> out=new ArrayList<>();for(Object v:(List<?>)value)out.add(canonical(v));return out;}
        if(value instanceof Number)return new BigDecimal(value.toString()).stripTrailingZeros();return value;
    }
    static String digest(Object value)throws Exception {
        byte[] bytes=JSON.toJSONBytes(canonical(JSON.parse(JSON.toJSONString(value),
                JSONReader.Feature.UseBigDecimalForDoubles,JSONReader.Feature.UseBigDecimalForFloats)));
        StringBuilder s=new StringBuilder();for(byte b:MessageDigest.getInstance("SHA-256").digest(bytes))s.append(String.format(Locale.ROOT,"%02x",b&255));return s.toString();
    }
    static void entity(Map<String,Object> rows,String type,Object original,String... fields)throws Exception {
        // Snapshot facades may return live references. Detach every entity.
        Object value=JSON.parseObject(JSON.toJSONBytes(original),original.getClass());
        if(value instanceof Position){
            Position p=(Position)value;p.setPnl(BigDecimal.ZERO);p.setLongLiqPrice(BigDecimal.ZERO);p.setShortLiqPrice(BigDecimal.ZERO);
            p.setLongBankruptcyPrice(BigDecimal.ZERO);p.setShortBankruptcyPrice(BigDecimal.ZERO);
            p.setRiskValid(false);p.setRiskStatus("PENDING_RECALC");p.setRiskUpdatedAt(0L);
        }
        StringBuilder key=new StringBuilder(type);
        for(String field:fields)key.append('\u001f').append(value.getClass().getMethod("get"+field).invoke(value));
        if(rows.put(key.toString(),value)!=null)throw new IllegalStateException("Duplicate business entity");
    }
    static Map<String,String> entityDigests(Map<String,Object> entities)throws Exception {
        Map<String,String> values=new TreeMap<>();
        for(Map.Entry<String,Object> entry:entities.entrySet())values.put(entry.getKey(),digest(entry.getValue()));
        return values;
    }
    static Map<String,Object> fieldDigests(Map<String,Object> entities)throws Exception {
        Map<String,Object> result=new TreeMap<>();
        for(Map.Entry<String,Object> entry:entities.entrySet()){
            Map<String,String> fields=new TreeMap<>();
            for(Map.Entry<String,Object> field:((Map<String,Object>)JSON.parse(JSON.toJSONString(entry.getValue()),
                    JSONReader.Feature.UseBigDecimalForDoubles,JSONReader.Feature.UseBigDecimalForFloats)).entrySet())
                fields.put(field.getKey(),digest(field.getValue()));
            result.put(entry.getKey(),fields);
        }
        return result;
    }
    public static void agentmain(String argument,Instrumentation unused)throws Exception {
        Path output=Paths.get(argument);if(!output.isAbsolute() ||Files.exists(output))throw new IllegalArgumentException("Fresh private output required");
        TradeStateCoordinator coordinator=SpringContextHolder.getBean(TradeStateCoordinator.class);
        AccountBalanceFacade balances=SpringContextHolder.getBean(AccountBalanceFacade.class);
        PositionFacade positions=SpringContextHolder.getBean(PositionFacade.class);
        DataFacade config=SpringContextHolder.getBean(DataFacade.class);
        OrderManager orders=SpringContextHolder.getBean(OrderManager.class);
        // Existing bootstrap inputs: these two DAO methods perform SELECTs only.
        MySqlDBTradeDao dao=SpringContextHolder.getBean(MySqlDBTradeDao.class);
        Map<String,Object> databaseSettings=new TreeMap<>();
        for(Object v:dao.loadAccountConfig())entity(databaseSettings,"ACCOUNT_CONFIG",v,"Location","UserID");
        for(Object v:dao.loadSymbolParas())entity(databaseSettings,"SYMBOL_PARA",v,"Location","UserID","SecurityID");
        List<Map<String,Object>> result=new ArrayList<>();
        for(String location:Arrays.asList("G89JFS","A3W2CG","B08ST8","FQT2D9","I7VFPX","L7N9MX","NXSNJE","P19RNS","PPQ9GI","UT3AQA")){
            result.add(coordinator.withPartitionLock(location,(Supplier<Map<String,Object>>)()->{
                try{
                    Map<String,Object> entities=new TreeMap<>();
                    for(Object v:balances.snapshotLocation(location))entity(entities,"ACCOUNT_BALANCE",v,"Location","UserID");
                    for(Object v:positions.snapshotLocation(location))entity(entities,"POSITION",v,"Location","UserID","SecurityID");
                    for(Object v:config.snapshotAccountConfigs(location))entity(entities,"ACCOUNT_CONFIG",v,"Location","UserID");
                    for(Object v:config.snapshotSymbolParas(location))entity(entities,"SYMBOL_PARA",v,"Location","UserID","SecurityID");
                    for(Object v:orders.snapshotLocation(location))entity(entities,"OPEN_ORDER",v,"Location","UserID","OrderID");
                    Map<String,Object> row=new LinkedHashMap<>();row.put("location",location);row.put("entities",entities.size());
                    row.put("financial_sha256",digest(entities));row.put("entity_digests",entityDigests(entities));
                    row.put("entity_fields",fieldDigests(entities));
                    Map<String,Object> exact=new TreeMap<>();
                    for(Map.Entry<String,Object> entry:entities.entrySet())if(entry.getValue() instanceof Position){
                        Position p=(Position)entry.getValue();Map<String,String> values=new TreeMap<>();
                        values.put("longVolume",p.getLongVolume().toPlainString());values.put("shortVolume",p.getShortVolume().toPlainString());
                        exact.put(entry.getKey(),values);
                    }
                    row.put("exact_position_volumes",exact);return row;
                }catch(Exception error){throw new IllegalStateException(error);}
            }));
        }
        Map<String,Object> proof=new LinkedHashMap<>();proof.put("scope","READ_ONLY_LIVE_BUSINESS_STATE_NOT_RECOVERY_AUTHORITY");
        proof.put("application_mutations",false);proof.put("locations",result);
        proof.put("database_settings",entityDigests(databaseSettings));
        Files.write(output,JSON.toJSONBytes(proof),StandardOpenOption.CREATE_NEW);
    }
}

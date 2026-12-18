package com.app.dc.service.state;

import java.lang.reflect.Method;
import java.security.MessageDigest;
import java.util.Arrays;

/** Runs offline against the exact candidate's classpath. No volumes or credentials. */
public final class T554TradeSnapshotProbe {
    private static final int DOMAIN_BYTES = 129 * 1024 * 1024;
    public static void main(String[] args) throws Exception {
        Class<?> codec = Class.forName("com.app.dc.service.state.TradeSnapshotWireFormat");
        Method encode = codec.getDeclaredMethod("encode", byte[].class, long.class);
        Method decode = codec.getDeclaredMethod("decode", byte[].class);
        byte[] plain = new byte[DOMAIN_BYTES];
        Arrays.fill(plain, (byte)'a');
        plain[0] = plain[plain.length-1] = '"';
        byte[] expected = MessageDigest.getInstance("SHA-256").digest(plain);
        byte[] wire = (byte[])encode.invoke(null, plain, 32L * 1024 * 1024);
        if (wire.length == 0 || wire.length > 32 * 1024 * 1024)
            throw new IllegalStateException("Trade snapshot exceeds Common transfer budget");
        plain = null;
        byte[] restored = (byte[])decode.invoke(null, (Object)wire);
        if (restored.length != DOMAIN_BYTES ||
                !MessageDigest.isEqual(expected, MessageDigest.getInstance("SHA-256").digest(restored)))
            throw new IllegalStateException("Trade snapshot payload changed");
        System.out.println("T554_TRADE_SNAPSHOT_129_MIB_ROUND_TRIP_PASS");
    }
}

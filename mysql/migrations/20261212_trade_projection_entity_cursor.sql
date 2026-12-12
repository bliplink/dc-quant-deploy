-- Match the existing Projection entity/cursor index on an empty installation.
-- Financial reconciliation uses this covering index before tenant acceptance.
SET @missing_entity_cursor := (
  SELECT COUNT(*) = 0 FROM information_schema.statistics
  WHERE table_schema = DATABASE()
    AND table_name = 'dc_trade_projection_mutation'
    AND index_name = 'idx_trade_projection_entity_cursor'
);
SET @ddl := IF(@missing_entity_cursor,
  'ALTER TABLE dc_trade_projection_mutation ADD INDEX idx_trade_projection_entity_cursor (entity_type,entity_key,source_epoch,journal_seq,mutation_index,partition_id), ALGORITHM=INPLACE, LOCK=NONE',
  'DO 0');
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- The retained Projection image predates both covering indexes. Match its
-- current source schema so source-range and predecessor audits also work.
SET @missing_audit_cursor := (
  SELECT COUNT(*) = 0 FROM information_schema.statistics
  WHERE table_schema = DATABASE()
    AND table_name = 'dc_trade_projection_event'
    AND index_name = 'idx_trade_projection_audit_cursor'
);
SET @ddl := IF(@missing_audit_cursor,
  'ALTER TABLE dc_trade_projection_event ADD INDEX idx_trade_projection_audit_cursor (partition_id,source_epoch,journal_seq,previous_epoch,previous_seq), ALGORITHM=INPLACE, LOCK=NONE',
  'DO 0');
PREPARE stmt FROM @ddl;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- Sales dashboard filters by date; its coverage query groups by currency.
-- Apply once after checking SHOW INDEX FROM order_metrics for these names.
-- InnoDB builds both secondary indexes online, preserving all table rows.
SET SESSION lock_wait_timeout = 5;
ALTER TABLE order_metrics
    ADD INDEX idx_order_metrics_date_sku (metric_date, sku_id),
    ADD INDEX idx_order_metrics_currency_date (currency_code, metric_date),
    ALGORITHM=INPLACE,
    LOCK=NONE;

-- Optional, run once after the app has created its tables and the TimescaleDB extension is installed on the server:
--   psql -d ems -f timescale.sql
-- Splits samples into daily chunks and compresses anything older than 7 days. Stop the app while it runs.
CREATE EXTENSION IF NOT EXISTS timescaledb;
SELECT create_hypertable('samples', 'ts', chunk_time_interval => INTERVAL '1 day', migrate_data => true);
ALTER TABLE samples SET (timescaledb.compress, timescaledb.compress_segmentby = 'tag_id', timescaledb.compress_orderby = 'ts');
SELECT add_compression_policy('samples', INTERVAL '7 days');

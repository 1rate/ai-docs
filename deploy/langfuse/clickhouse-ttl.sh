#!/bin/sh
set -e

# Wait until Langfuse created all tables covered by clickhouse-ttl.sql.
until [ "$(clickhouse-client --host clickhouse --user clickhouse --password clickhouse \
  --query "SELECT count() FROM system.tables WHERE database = 'default' AND name IN ('traces', 'observations', 'scores', 'events_full', 'events_core')")" = "5" ]; do
  sleep 5
done

clickhouse-client --host clickhouse --user clickhouse --password clickhouse \
  --multiquery < /ttl.sql

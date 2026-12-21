ALTER TABLE traces MODIFY TTL toDateTime(timestamp) + INTERVAL 30 DAY;
ALTER TABLE observations MODIFY TTL toDateTime(start_time) + INTERVAL 30 DAY;
ALTER TABLE scores MODIFY TTL toDateTime(timestamp) + INTERVAL 30 DAY;
ALTER TABLE events_full MODIFY TTL toDateTime(start_time) + INTERVAL 30 DAY;
ALTER TABLE events_core MODIFY TTL toDateTime(start_time) + INTERVAL 30 DAY;

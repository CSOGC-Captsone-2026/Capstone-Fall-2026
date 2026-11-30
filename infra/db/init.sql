-- Astronaut Digital Twin telemetry database
-- Initial schema for the CURRENT PROVISIONAL packet layout.
--
-- Input contract: decoder.Packet.to_dict()
-- {
--   "received_at": <Unix epoch seconds>,
--   "seq": <integer or null>,
--   "gap_before": <integer>,
--   "header": { ... },
--   "readings": {
--     "<channel>": {
--       "value": <number or null>,
--       "unit": "<unit>",
--       "quality": "ok" | "stale" | "suspect" | "fault"
--     }
--   }
-- }
--
-- The channel list is deliberately not hard-coded in the schema. New or
-- changed channels in packet_layout.yaml can be stored without ALTER TABLE.
-- This file is run automatically only when PostgreSQL initializes an EMPTY
-- data directory (i.e. on first creation of the Docker volume).

CREATE EXTENSION IF NOT EXISTS timescaledb;

-- One row per decoded packet. This is an ordinary PostgreSQL table because
-- packet metadata is not itself the high-volume time-series measurement table.
CREATE TABLE IF NOT EXISTS telemetry_packets (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id       TEXT NOT NULL DEFAULT 'primary',
    received_at     TIMESTAMPTZ NOT NULL,
    seq             INTEGER,
    gap_before      INTEGER NOT NULL DEFAULT 0 CHECK (gap_before >= 0),
    header          JSONB NOT NULL DEFAULT '{}'::jsonb,
    inserted_at     TIMESTAMPTZ NOT NULL DEFAULT now(),

    CHECK (seq IS NULL OR (seq >= 0 AND seq <= 65535)),
    CHECK (jsonb_typeof(header) = 'object')
);

COMMENT ON TABLE telemetry_packets IS
    'One record for each successfully decoded telemetry packet.';
COMMENT ON COLUMN telemetry_packets.source_id IS
    'Logical suit/sensor source identifier. Defaults to primary for the single-source prototype.';
COMMENT ON COLUMN telemetry_packets.received_at IS
    'Packet receive/decode timestamp converted from Packet.received_at Unix epoch seconds.';
COMMENT ON COLUMN telemetry_packets.header IS
    'Decoded packet header fields, e.g. bio_status, env_status, valid_mask.';

CREATE INDEX IF NOT EXISTS idx_telemetry_packets_received_at
    ON telemetry_packets (received_at DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_packets_source_received
    ON telemetry_packets (source_id, received_at DESC);

-- One row per channel reading in a packet. `time` is the packet's received_at
-- timestamp because the current Packet model does not provide per-sensor
-- measurement timestamps.
CREATE TABLE IF NOT EXISTS telemetry_readings (
    time            TIMESTAMPTZ NOT NULL,
    id              BIGINT GENERATED ALWAYS AS IDENTITY,
    packet_id       BIGINT NOT NULL REFERENCES telemetry_packets(id) ON DELETE CASCADE,
    source_id       TEXT NOT NULL DEFAULT 'primary',
    sensor_name     TEXT NOT NULL,
    value           DOUBLE PRECISION,
    unit            TEXT NOT NULL,
    quality         TEXT NOT NULL,

    CONSTRAINT telemetry_readings_pk PRIMARY KEY (time, id),
    CONSTRAINT telemetry_readings_quality_check
        CHECK (quality IN ('ok', 'stale', 'suspect', 'fault')),
    CONSTRAINT telemetry_readings_sensor_name_check
        CHECK (length(trim(sensor_name)) > 0),
    CONSTRAINT telemetry_readings_unit_check
        CHECK (length(trim(unit)) > 0),
    CONSTRAINT telemetry_readings_value_check
        CHECK (value IS NULL OR quality <> 'fault')
);

COMMENT ON TABLE telemetry_readings IS
    'Time-series measurements; one row per sensor channel per decoded packet.';
COMMENT ON COLUMN telemetry_readings.time IS
    'Packet receive timestamp. The current decoder does not expose per-channel timestamps.';
COMMENT ON COLUMN telemetry_readings.value IS
    'Engineering-unit value after decoder scaling; NULL is expected for sensor fault readings.';
COMMENT ON COLUMN telemetry_readings.quality IS
    'Decoder quality classification: ok, stale, suspect, or fault.';

-- Convert the readings table to a TimescaleDB hypertable. The time column is
-- included in the primary key as required for a hypertable unique constraint.
SELECT create_hypertable(
    'telemetry_readings',
    'time',
    if_not_exists => TRUE
);

CREATE INDEX IF NOT EXISTS idx_telemetry_readings_sensor_time
    ON telemetry_readings (sensor_name, time DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_readings_source_sensor_time
    ON telemetry_readings (source_id, sensor_name, time DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_readings_packet
    ON telemetry_readings (packet_id);

-- Handy view for dashboard queries: joins readings to packet sequence and
-- packet-loss metadata while retaining the raw packet-level table.
CREATE OR REPLACE VIEW telemetry_readings_with_packet AS
SELECT
    r.time,
    r.id AS reading_id,
    r.packet_id,
    r.source_id,
    r.sensor_name,
    r.value,
    r.unit,
    r.quality,
    p.seq,
    p.gap_before,
    p.header
FROM telemetry_readings AS r
JOIN telemetry_packets AS p
  ON p.id = r.packet_id;

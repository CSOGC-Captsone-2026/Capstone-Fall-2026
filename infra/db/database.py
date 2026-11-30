"""
Database access layer for the astronaut digital-twin telemetry pipeline.

Expected input:
    decoder.Packet
or the dictionary returned by:
    packet.to_dict()

Current decoder dictionary shape:
{
    "received_at": 1730000000.0,  # Unix epoch seconds
    "seq": 12,
    "gap_before": 0,
    "header": {"bio_status": 1, "env_status": 1, "valid_mask": 8191},
    "readings": {
        "heart_rate": {"value": 72.0, "unit": "bpm", "quality": "ok"},
        ...
    },
}

Install dependency:
    pip install "psycopg[binary]>=3.2"

Connection settings are read from the environment. The defaults match the
current docker-compose.yaml development database.
"""

from __future__ import annotations

import math
import os
from datetime import datetime, timezone
from typing import Any, Mapping

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


class TelemetryDatabaseError(Exception):
    """Raised when telemetry input is invalid or a database operation fails."""


class TelemetryDatabase:
    """Small database interface for inserting and querying telemetry."""

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        dbname: str | None = None,
        user: str | None = None,
        password: str | None = None,
        connect_timeout: int = 5,
    ) -> None:
        self._connect_kwargs = {
            "host": host or os.getenv("DB_HOST", "localhost"),
            "port": port or int(os.getenv("DB_PORT", "5432")),
            "dbname": dbname or os.getenv("DB_NAME", "twin"),
            "user": user or os.getenv("DB_USER", "postgres"),
            "password": password or os.getenv("DB_PASSWORD", "devpassword"),
            "connect_timeout": connect_timeout,
        }

    def _connect(self) -> psycopg.Connection:
        """Open a new connection. Each public operation owns its connection."""
        try:
            return psycopg.connect(**self._connect_kwargs)
        except psycopg.Error as exc:
            raise TelemetryDatabaseError(
                f"Could not connect to PostgreSQL at "
                f"{self._connect_kwargs['host']}:{self._connect_kwargs['port']}: {exc}"
            ) from exc

    @staticmethod
    def _packet_dict(packet: Any) -> dict[str, Any]:
        """Accept either a decoder Packet object or Packet.to_dict() output."""
        if hasattr(packet, "to_dict") and callable(packet.to_dict):
            packet = packet.to_dict()

        if not isinstance(packet, Mapping):
            raise TelemetryDatabaseError(
                "packet must be a decoder Packet or a mapping returned by Packet.to_dict()"
            )

        required = {"received_at", "seq", "gap_before", "header", "readings"}
        missing = required.difference(packet.keys())
        if missing:
            raise TelemetryDatabaseError(
                f"Packet is missing required field(s): {', '.join(sorted(missing))}"
            )

        return dict(packet)

    @staticmethod
    def _validate_packet(packet: Mapping[str, Any]) -> tuple[datetime, int | None, int, dict, dict]:
        """Validate and normalize the decoder's packet representation."""
        try:
            received_at = float(packet["received_at"])
            if not math.isfinite(received_at):
                raise ValueError("received_at must be finite")
            timestamp = datetime.fromtimestamp(received_at, tz=timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            raise TelemetryDatabaseError(
                f"Invalid packet received_at value: {packet.get('received_at')!r}"
            ) from exc

        seq = packet["seq"]
        if seq is not None:
            if isinstance(seq, bool) or not isinstance(seq, int) or not 0 <= seq <= 65535:
                raise TelemetryDatabaseError("seq must be an integer from 0 to 65535, or None")

        gap_before = packet["gap_before"]
        if isinstance(gap_before, bool) or not isinstance(gap_before, int) or gap_before < 0:
            raise TelemetryDatabaseError("gap_before must be a non-negative integer")

        header = packet["header"]
        readings = packet["readings"]
        if not isinstance(header, Mapping):
            raise TelemetryDatabaseError("header must be a mapping")
        if not isinstance(readings, Mapping):
            raise TelemetryDatabaseError("readings must be a mapping")

        return timestamp, seq, gap_before, dict(header), dict(readings)

    @staticmethod
    def _normalize_readings(readings: Mapping[str, Any]) -> list[tuple[str, float | None, str, str]]:
        """Convert {channel: {value, unit, quality}} to database rows."""
        rows: list[tuple[str, float | None, str, str]] = []

        for sensor_name, reading in readings.items():
            if not isinstance(sensor_name, str) or not sensor_name.strip():
                raise TelemetryDatabaseError("Every reading must have a non-empty sensor name")
            if not isinstance(reading, Mapping):
                raise TelemetryDatabaseError(
                    f"Reading {sensor_name!r} must contain value, unit, and quality"
                )

            missing = {"value", "unit", "quality"}.difference(reading.keys())
            if missing:
                raise TelemetryDatabaseError(
                    f"Reading {sensor_name!r} is missing: {', '.join(sorted(missing))}"
                )

            value = reading["value"]
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise TelemetryDatabaseError(
                        f"Reading {sensor_name!r} value must be numeric or None"
                    )
                value = float(value)
                if not math.isfinite(value):
                    raise TelemetryDatabaseError(
                        f"Reading {sensor_name!r} value must be finite or None"
                    )

            unit = reading["unit"]
            quality = reading["quality"]
            if not isinstance(unit, str) or not unit.strip():
                raise TelemetryDatabaseError(
                    f"Reading {sensor_name!r} must have a non-empty unit"
                )
            if quality not in {"ok", "stale", "suspect", "fault"}:
                raise TelemetryDatabaseError(
                    f"Reading {sensor_name!r} has unsupported quality {quality!r}"
                )
            if quality == "fault" and value is not None:
                raise TelemetryDatabaseError(
                    f"Fault reading {sensor_name!r} must have value=None"
                )

            rows.append((sensor_name, value, unit, quality))

        return rows

    def health_check(self) -> bool:
        """Return True if PostgreSQL accepts a simple query."""
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1")
            return True
        except (TelemetryDatabaseError, psycopg.Error):
            return False

    def insert_packet(self, packet: Any, source_id: str = "primary") -> int:
        """
        Insert one packet and all its sensor readings atomically.

        Returns the generated telemetry_packets.id. If any reading insert
        fails, the packet insert and all reading inserts are rolled back.
        """
        if not isinstance(source_id, str) or not source_id.strip():
            raise TelemetryDatabaseError("source_id must be a non-empty string")

        packet_data = self._packet_dict(packet)
        timestamp, seq, gap_before, header, readings = self._validate_packet(packet_data)
        reading_rows = self._normalize_readings(readings)

        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO telemetry_packets
                            (source_id, received_at, seq, gap_before, header)
                        VALUES (%s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (source_id, timestamp, seq, gap_before, Jsonb(header)),
                    )
                    packet_id = cur.fetchone()[0]

                    if reading_rows:
                        cur.executemany(
                            """
                            INSERT INTO telemetry_readings
                                (time, packet_id, source_id, sensor_name, value, unit, quality)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            """,
                            [
                                (timestamp, packet_id, source_id, name, value, unit, quality)
                                for name, value, unit, quality in reading_rows
                            ],
                        )

            return packet_id
        except psycopg.Error as exc:
            raise TelemetryDatabaseError(f"Failed to insert telemetry packet: {exc}") from exc

    def fetch_latest_readings(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return the newest readings across all channels, newest first."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise TelemetryDatabaseError("limit must be a positive integer")

        try:
            with self._connect() as conn:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(
                        """
                        SELECT time, packet_id, source_id, sensor_name,
                               value, unit, quality
                        FROM telemetry_readings
                        ORDER BY time DESC, id DESC
                        LIMIT %s
                        """,
                        (limit,),
                    )
                    return list(cur.fetchall())
        except psycopg.Error as exc:
            raise TelemetryDatabaseError(f"Failed to fetch latest readings: {exc}") from exc

    def fetch_sensor_history(
        self,
        sensor_name: str,
        *,
        since: datetime | None = None,
        limit: int = 1000,
        source_id: str = "primary",
    ) -> list[dict[str, Any]]:
        """Return recent history for one sensor, oldest first."""
        if not isinstance(sensor_name, str) or not sensor_name.strip():
            raise TelemetryDatabaseError("sensor_name must be a non-empty string")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise TelemetryDatabaseError("limit must be a positive integer")
        if since is not None and since.tzinfo is None:
            raise TelemetryDatabaseError("since must be timezone-aware")

        query = """
            SELECT time, packet_id, source_id, sensor_name, value, unit, quality
            FROM telemetry_readings
            WHERE sensor_name = %s AND source_id = %s
        """
        params: list[Any] = [sensor_name, source_id]

        if since is not None:
            query += " AND time >= %s"
            params.append(since.astimezone(timezone.utc))

        query += " ORDER BY time DESC LIMIT %s"
        params.append(limit)

        try:
            with self._connect() as conn:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(query, params)
                    # Return chronological order for plotting.
                    return list(reversed(cur.fetchall()))
        except psycopg.Error as exc:
            raise TelemetryDatabaseError(
                f"Failed to fetch history for sensor {sensor_name!r}: {exc}"
            ) from exc


if __name__ == "__main__":
    db = TelemetryDatabase()
    if db.health_check():
        print("Database connection successful.")
    else:
        raise SystemExit(
            "Database connection failed. Check that Docker Compose is running "
            "and DB_HOST/DB_NAME/DB_USER/DB_PASSWORD are correct."
        )

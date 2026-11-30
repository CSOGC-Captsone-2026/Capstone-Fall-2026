"""
Live telemetry ingestion: serial bytes -> StreamDecoder -> TimescaleDB.

This module deliberately keeps database code out of decoder.py. It accepts the
existing decoder and database objects, so the same ingestion path can be used
with a real serial port or with chunks from a simulator.

Install dependencies:
    pip install "psycopg[binary]>=3.2" pyserial

Example (live hardware):
    from decoder import PacketLayout, StreamDecoder, serial_chunks
    from database import TelemetryDatabase
    from ingestion import TelemetryIngestor

    layout = PacketLayout.from_yaml("packet_layout.yaml")
    decoder = StreamDecoder(layout)
    db = TelemetryDatabase()
    ingestor = TelemetryIngestor(decoder, db, source_id="astronaut-1")

    for chunk in serial_chunks("/dev/ttyUSB0", 115200):
        ingestor.ingest_chunk(chunk)

For the simulator, call ingestor.store_packets(packets) after decode_session().
See the notes in the project README / chat for synthetic timestamp handling.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable
from pathlib import Path
import sys


PacketCallback = Callable[[Any, int], None]


@dataclass
class IngestionStats:
    """Counts packets accepted by the database and bytes passed to the decoder."""

    bytes_received: int = 0
    packets_decoded: int = 0
    packets_stored: int = 0


class TelemetryIngestor:
    """Connect a StreamDecoder to TelemetryDatabase."""

    def __init__(
        self,
        decoder: Any,
        database: Any,
        *,
        source_id: str = "primary",
        on_packet_stored: PacketCallback | None = None,
    ) -> None:
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("source_id must be a non-empty string")

        self.decoder = decoder
        self.database = database
        self.source_id = source_id
        self.on_packet_stored = on_packet_stored
        self.stats = IngestionStats()

    def store_packets(self, packets: Iterable[Any]) -> list[int]:
        """
        Store already-decoded Packet objects.

        Returns the database packet IDs in the same order as the packets.
        """
        packet_ids: list[int] = []
        for packet in packets:
            self.stats.packets_decoded += 1
            packet_id = self.database.insert_packet(packet, source_id=self.source_id)
            self.stats.packets_stored += 1
            packet_ids.append(packet_id)

            if self.on_packet_stored is not None:
                self.on_packet_stored(packet, packet_id)

        return packet_ids

    def ingest_chunk(self, chunk: bytes) -> list[int]:
        """
        Feed one serial byte chunk to the decoder and store any complete packets.

        The decoder may return zero, one, or multiple packets for a chunk.
        """
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError("chunk must be bytes-like")
        if not chunk:
            return []

        self.stats.bytes_received += len(chunk)
        packets = self.decoder.feed(bytes(chunk))
        return self.store_packets(packets)

    def ingest_chunks(self, chunks: Iterable[bytes]) -> list[int]:
        """Consume a stream of byte chunks until the iterable is exhausted."""
        packet_ids: list[int] = []
        for chunk in chunks:
            packet_ids.extend(self.ingest_chunk(chunk))
        return packet_ids


def ingest_serial(
    decoder: Any,
    database: Any,
    port: str,
    *,
    baud: int = 115200,
    source_id: str = "primary",
    on_packet_stored: PacketCallback | None = None,
) -> TelemetryIngestor:
    """
    Run continuous serial ingestion.

    This function blocks while the serial_chunks iterator is running. Stop it
    with Ctrl+C or by closing the serial iterator in the calling application.
    """
    # Import from the project's decoder module at call time. This avoids
    # requiring a particular decoder.py package layout when using the class.
    try:
        repo_root = Path(__file__).resolve().parents[2]
        decoder_path = repo_root / "src" / "twin" / "serial-decoder" / "decoder.py"

        import importlib.util

        spec = importlib.util.spec_from_file_location("telemetry_decoder", decoder_path)
        if spec is None or spec.loader is None:
            raise ImportError
        decoder_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(decoder_module)
        serial_chunks = decoder_module.serial_chunks
    except (ImportError, AttributeError, FileNotFoundError) as exc:
        raise ImportError(
            "Could not import serial_chunks from decoder.py. Ensure decoder.py "
            "exists at src/twin/serial-decoder/decoder.py, or use TelemetryIngestor "
            "with your own serial byte iterator."
        ) from exc

    ingestor = TelemetryIngestor(
        decoder,
        database,
        source_id=source_id,
        on_packet_stored=on_packet_stored,
    )
    ingestor.ingest_chunks(serial_chunks(port, baud))
    return ingestor

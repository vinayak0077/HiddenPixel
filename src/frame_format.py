"""Chunk layout carried inside one video frame (before Reed-Solomon).

frame data (FRAME_DATA_BYTES) = header (HEADER_SIZE) + payload (CHUNK_PAYLOAD_SIZE)

Header fields, big-endian:
    magic(2) version(1) kind(1) file_id(8) group_id(4) group_pos(2)
    chunk_index(4) stream_len(8) payload_crc(4) header_crc(4)

header_crc covers every header byte before it; payload_crc covers the full,
zero-padded payload. Real payload lengths are not stored: they follow from
stream_len, so a chunk rebuilt from parity needs no extra information.
"""
import os
import struct
import zlib
from dataclasses import dataclass

import config

KIND_DATA = 0
KIND_PARITY = 1

_BODY = struct.Struct(">2sBB8sIHIQI")   # everything except header_crc
_CRC = struct.Struct(">I")
HEADER_SIZE = _BODY.size + _CRC.size
CHUNK_PAYLOAD_SIZE = config.FRAME_DATA_BYTES - HEADER_SIZE

assert CHUNK_PAYLOAD_SIZE > 0


class ChunkFormatError(Exception):
    """A frame's bytes are not a valid chunk."""


class HeaderCRCError(ChunkFormatError):
    pass


class PayloadCRCError(ChunkFormatError):
    pass


@dataclass
class Chunk:
    kind: int
    file_id: bytes          # 8 bytes
    group_id: int
    group_pos: int          # data: 0..group_size-1; parity: group_size
    chunk_index: int        # data: global index; parity: first data index of group
    stream_len: int         # total bytes of the chunked stream
    payload: bytes          # always CHUNK_PAYLOAD_SIZE bytes (zero padded)

    def data(self):
        """Payload without padding (parity payloads are always full size)."""
        if self.kind == KIND_PARITY:
            return self.payload
        return self.payload[:expected_payload_len(self.chunk_index, self.stream_len)]


def total_data_chunks(stream_len):
    return -(-stream_len // CHUNK_PAYLOAD_SIZE)


def expected_payload_len(chunk_index, stream_len):
    return max(0, min(CHUNK_PAYLOAD_SIZE, stream_len - chunk_index * CHUNK_PAYLOAD_SIZE))


def group_size(group_id, stream_len):
    """Data chunks in a group (the last group may be short)."""
    left = total_data_chunks(stream_len) - group_id * config.PARITY_GROUP_N
    return max(0, min(config.PARITY_GROUP_N, left))


def total_groups(stream_len):
    return -(-total_data_chunks(stream_len) // config.PARITY_GROUP_N)


def pack_chunk(chunk):
    """Chunk -> FRAME_DATA_BYTES bytes, ready for Reed-Solomon."""
    if len(chunk.file_id) != 8:
        raise ValueError("file_id must be 8 bytes")
    if len(chunk.payload) > CHUNK_PAYLOAD_SIZE:
        raise ValueError("payload too large")
    payload = chunk.payload.ljust(CHUNK_PAYLOAD_SIZE, b"\x00")
    body = _BODY.pack(config.MAGIC, config.FORMAT_VERSION, chunk.kind, chunk.file_id,
                      chunk.group_id, chunk.group_pos, chunk.chunk_index,
                      chunk.stream_len, zlib.crc32(payload))
    return body + _CRC.pack(zlib.crc32(body)) + payload


def parse_chunk(frame_data):
    """FRAME_DATA_BYTES bytes -> Chunk. Raises ChunkFormatError on any doubt."""
    if len(frame_data) != config.FRAME_DATA_BYTES:
        raise ChunkFormatError(f"expected {config.FRAME_DATA_BYTES} bytes, got {len(frame_data)}")
    body = frame_data[:_BODY.size]
    (header_crc,) = _CRC.unpack_from(frame_data, _BODY.size)
    if zlib.crc32(body) != header_crc:
        raise HeaderCRCError("header CRC mismatch")
    magic, version, kind, file_id, group_id, group_pos, chunk_index, stream_len, payload_crc = \
        _BODY.unpack(body)
    if magic != config.MAGIC or version != config.FORMAT_VERSION:
        raise ChunkFormatError("bad magic or unsupported format version")
    if kind not in (KIND_DATA, KIND_PARITY):
        raise ChunkFormatError(f"unknown chunk kind {kind}")
    payload = bytes(frame_data[HEADER_SIZE:])
    if zlib.crc32(payload) != payload_crc:
        raise PayloadCRCError("payload CRC mismatch")
    return Chunk(kind, file_id, group_id, group_pos, chunk_index, stream_len, payload)


def new_file_id():
    return os.urandom(8)


def split_stream(stream, file_id):
    """Cut a byte stream into data chunks (grouping fields filled in)."""
    n, size = config.PARITY_GROUP_N, CHUNK_PAYLOAD_SIZE
    return [
        Chunk(KIND_DATA, file_id, i // n, i % n, i, len(stream),
              stream[i * size:(i + 1) * size].ljust(size, b"\x00"))
        for i in range(total_data_chunks(len(stream)))
    ]

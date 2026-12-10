"""Forward error correction.

Layer 1, per frame: reedsolo codes each frame's FRAME_DATA_BYTES as
RS_BLOCKS_PER_FRAME blocks of 255 bytes (RS_NSYM parity bytes each, so up to
RS_NSYM // 2 wrong bytes are fixed per block).

Layer 2, across frames: one XOR parity chunk per group of PARITY_GROUP_N data
chunks rebuilds exactly one missing data chunk of that group.

Nothing is guessed: a frame is only accepted if Reed-Solomon succeeds AND both
chunk CRCs pass, and a group with more than one missing chunk raises.
"""
import config
import frame_format as ff
from reedsolo import RSCodec, ReedSolomonError

_codec = RSCodec(config.RS_NSYM)


class FecError(Exception):
    pass


class UnrecoverableFrameError(FecError):
    """Reed-Solomon failed or the CRCs rejected the corrected bytes."""


class InconsistentChunkError(FecError):
    """Chunks handed to a group operation do not belong together."""


class UnrecoverableGroupError(FecError):
    def __init__(self, group_id, missing):
        super().__init__(f"group {group_id}: cannot rebuild, missing positions {missing}")
        self.group_id = group_id
        self.missing = missing


# --- per frame ------------------------------------------------------------

def rs_encode(frame_data):
    """FRAME_DATA_BYTES -> FRAME_CODED_BYTES."""
    if len(frame_data) != config.FRAME_DATA_BYTES:
        raise ValueError(f"need {config.FRAME_DATA_BYTES} bytes, got {len(frame_data)}")
    return bytes(_codec.encode(bytes(frame_data)))


def rs_decode(coded):
    """FRAME_CODED_BYTES (extra trailing padding is ignored) -> FRAME_DATA_BYTES."""
    if len(coded) < config.FRAME_CODED_BYTES:
        raise UnrecoverableFrameError("frame shorter than expected")
    try:
        out = _codec.decode(bytes(coded[:config.FRAME_CODED_BYTES]))
    except ReedSolomonError as e:
        raise UnrecoverableFrameError(f"Reed-Solomon: {e}") from e
    if isinstance(out, tuple):      # reedsolo >= 1.0 returns (message, message+ecc, errata)
        out = out[0]
    return bytes(out)


def encode_frame(chunk):
    """Chunk -> RS-coded bytes for the cell grid."""
    return rs_encode(ff.pack_chunk(chunk))


def decode_frame(coded):
    """RS-coded bytes -> verified Chunk, or UnrecoverableFrameError."""
    try:
        return ff.parse_chunk(rs_decode(coded))
    except ff.ChunkFormatError as e:
        raise UnrecoverableFrameError(str(e)) from e


# --- across frames --------------------------------------------------------

def _xor(payloads):
    acc = 0
    for p in payloads:
        acc ^= int.from_bytes(p, "big")
    return acc.to_bytes(ff.CHUNK_PAYLOAD_SIZE, "big")


def _check(chunk, kind, pos, group_id, file_id, stream_len):
    if (chunk.kind != kind or chunk.group_id != group_id or chunk.group_pos != pos
            or chunk.file_id != file_id or chunk.stream_len != stream_len):
        raise InconsistentChunkError(f"chunk at group {group_id} pos {pos} does not match its group")


def build_parity(group_chunks):
    """XOR parity chunk for one complete group of data chunks (in position order)."""
    if not group_chunks:
        raise ValueError("empty group")
    first = group_chunks[0]
    gid, fid, slen = first.group_id, first.file_id, first.stream_len
    if len(group_chunks) != ff.group_size(gid, slen):
        raise InconsistentChunkError("group is not complete")
    for pos, c in enumerate(group_chunks):
        _check(c, ff.KIND_DATA, pos, gid, fid, slen)
    return ff.Chunk(ff.KIND_PARITY, fid, gid, len(group_chunks),
                    gid * config.PARITY_GROUP_N, slen,
                    _xor(c.payload for c in group_chunks))


def recover_group(group_id, file_id, stream_len, data_chunks, parity):
    """Return (all data chunks in order, rebuilt positions).

    data_chunks: {group_pos: Chunk} of chunks that decoded fine.
    parity: the group's parity Chunk, or None if it was lost.
    Raises UnrecoverableGroupError if more than one chunk is missing, or one is
    missing and parity is not available.
    """
    size = ff.group_size(group_id, stream_len)
    for pos, c in data_chunks.items():
        if not 0 <= pos < size:
            raise InconsistentChunkError(f"position {pos} outside group of {size}")
        _check(c, ff.KIND_DATA, pos, group_id, file_id, stream_len)
    missing = [p for p in range(size) if p not in data_chunks]
    if not missing:
        return [data_chunks[p] for p in range(size)], []
    if len(missing) > 1 or parity is None:
        raise UnrecoverableGroupError(group_id, missing)
    _check(parity, ff.KIND_PARITY, size, group_id, file_id, stream_len)
    pos = missing[0]
    payload = _xor([parity.payload] + [c.payload for c in data_chunks.values()])
    rebuilt = ff.Chunk(ff.KIND_DATA, file_id, group_id, pos,
                       group_id * config.PARITY_GROUP_N + pos, stream_len, payload)
    out = dict(data_chunks)
    out[pos] = rebuilt
    return [out[p] for p in range(size)], [pos]

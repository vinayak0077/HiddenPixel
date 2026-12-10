"""Run: python -m unittest discover -s tests -v   (or: python -m pytest tests)"""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import config
import fec
import frame_format as ff

RS_FIXABLE = config.RS_NSYM // 2          # wrong bytes fixable per 255-byte block


def make_stream(extra=1000, full_chunks=45, seed=1):
    """46 chunks -> groups of 20, 20 and 6 (short last group, short last chunk)."""
    rng = random.Random(seed)
    return rng.randbytes(full_chunks * ff.CHUNK_PAYLOAD_SIZE + extra)


def corrupt(coded, per_block, seed=2):
    """XOR `per_block` distinct bytes in every 255-byte block with nonzero noise."""
    rng = random.Random(seed)
    out = bytearray(coded)
    for b in range(config.RS_BLOCKS_PER_FRAME):
        for i in rng.sample(range(config.RS_BLOCK_SIZE), per_block):
            out[b * config.RS_BLOCK_SIZE + i] ^= rng.randint(1, 255)
    return bytes(out)


class Layout(unittest.TestCase):
    def test_sizes_fit(self):
        self.assertEqual(config.FRAME_DATA_BYTES, ff.HEADER_SIZE + ff.CHUNK_PAYLOAD_SIZE)
        self.assertLessEqual(config.FRAME_CODED_BYTES, config.FRAME_RAW_BYTES)
        self.assertEqual(config.RS_NSYM, 51)

    def test_pack_parse_roundtrip(self):
        c = ff.split_stream(make_stream(), ff.new_file_id())[3]
        self.assertEqual(ff.parse_chunk(ff.pack_chunk(c)), c)

    def test_header_crc_detected(self):
        raw = bytearray(ff.pack_chunk(ff.split_stream(b"x" * 10, b"A" * 8)[0]))
        raw[5] ^= 0x01                                   # inside file_id
        with self.assertRaises(ff.HeaderCRCError):
            ff.parse_chunk(bytes(raw))

    def test_payload_crc_detected(self):
        raw = bytearray(ff.pack_chunk(ff.split_stream(b"x" * 10, b"A" * 8)[0]))
        raw[-1] ^= 0x80
        with self.assertRaises(ff.PayloadCRCError):
            ff.parse_chunk(bytes(raw))


class PerFrameRS(unittest.TestCase):
    def setUp(self):
        self.chunk = ff.split_stream(make_stream(), b"FILEID01")[7]
        self.coded = fec.encode_frame(self.chunk)

    def test_clean_frame(self):
        self.assertEqual(len(self.coded), config.FRAME_CODED_BYTES)
        self.assertEqual(fec.decode_frame(self.coded), self.chunk)

    def test_corrupted_bytes_are_corrected(self):
        bad = corrupt(self.coded, RS_FIXABLE)            # worst case the code can fix
        self.assertNotEqual(bad, self.coded)
        self.assertEqual(fec.decode_frame(bad), self.chunk)

    def test_burst_in_one_block_is_corrected(self):
        bad = bytearray(self.coded)
        for i in range(RS_FIXABLE):
            bad[100 + i] ^= 0xFF
        self.assertEqual(fec.decode_frame(bytes(bad)), self.chunk)

    def test_trailing_padding_is_ignored(self):
        padded = self.coded + bytes(config.FRAME_RAW_BYTES - config.FRAME_CODED_BYTES)
        self.assertEqual(fec.decode_frame(padded), self.chunk)

    def test_too_much_damage_is_reported_not_guessed(self):
        for seed in range(3):
            bad = corrupt(self.coded, RS_FIXABLE + 15, seed=seed)
            with self.assertRaises(fec.UnrecoverableFrameError):
                fec.decode_frame(bad)
        with self.assertRaises(fec.UnrecoverableFrameError):
            fec.decode_frame(random.Random(9).randbytes(config.FRAME_CODED_BYTES))


class CrossFrameParity(unittest.TestCase):
    def setUp(self):
        self.fid = b"FILEID01"
        self.stream = make_stream()
        self.chunks = ff.split_stream(self.stream, self.fid)
        self.slen = len(self.stream)
        self.groups = [self.chunks[i:i + config.PARITY_GROUP_N]
                       for i in range(0, len(self.chunks), config.PARITY_GROUP_N)]
        self.parity = [fec.build_parity(g) for g in self.groups]

    def recover(self, gid, drop, lose_parity=False):
        have = {c.group_pos: c for c in self.groups[gid] if c.group_pos not in drop}
        par = None if lose_parity else self.parity[gid]
        return fec.recover_group(gid, self.fid, self.slen, have, par)

    def test_group_layout(self):
        self.assertEqual([len(g) for g in self.groups], [20, 20, 6])

    def test_each_single_missing_chunk_is_rebuilt_exactly(self):
        for gid, g in enumerate(self.groups):
            for pos in range(len(g)):
                chunks, rebuilt = self.recover(gid, {pos})
                self.assertEqual(rebuilt, [pos])
                self.assertEqual(chunks, g)              # byte-exact, incl. padding

    def test_rebuilt_short_last_chunk_trims_to_original(self):
        chunks, _ = self.recover(2, {5})                 # last chunk of the stream
        self.assertEqual(chunks[5].data(), self.stream[-1000:])
        self.assertEqual(b"".join(c.data() for g in (self.groups[0], self.groups[1], chunks)
                                  for c in g), self.stream)

    def test_nothing_missing_needs_no_parity(self):
        chunks, rebuilt = self.recover(0, set(), lose_parity=True)
        self.assertEqual((chunks, rebuilt), (self.groups[0], []))

    def test_two_missing_is_reported(self):
        with self.assertRaises(fec.UnrecoverableGroupError) as cm:
            self.recover(0, {3, 11})
        self.assertEqual(cm.exception.missing, [3, 11])

    def test_missing_chunk_and_missing_parity_is_reported(self):
        with self.assertRaises(fec.UnrecoverableGroupError):
            self.recover(1, {4}, lose_parity=True)

    def test_foreign_chunk_is_rejected(self):
        have = {c.group_pos: c for c in self.groups[0]}
        have[2] = self.groups[1][2]                      # right position, wrong group
        with self.assertRaises(fec.InconsistentChunkError):
            fec.recover_group(0, self.fid, self.slen, have, self.parity[0])


class EndToEnd(unittest.TestCase):
    def test_destroyed_frame_is_rebuilt_from_parity(self):
        fid = b"FILEID01"
        stream = make_stream()
        group = ff.split_stream(stream, fid)[:config.PARITY_GROUP_N]
        frames = [fec.encode_frame(c) for c in group + [fec.build_parity(group)]]

        frames[6] = random.Random(5).randbytes(config.FRAME_CODED_BYTES)   # destroyed
        frames[13] = corrupt(frames[13], RS_FIXABLE)                       # damaged but fixable

        data, parity = {}, None
        for f in frames:
            try:
                c = fec.decode_frame(f)
            except fec.UnrecoverableFrameError:
                continue
            if c.kind == ff.KIND_PARITY:
                parity = c
            else:
                data[c.group_pos] = c
        self.assertNotIn(6, data)
        chunks, rebuilt = fec.recover_group(0, fid, len(stream), data, parity)
        self.assertEqual(rebuilt, [6])
        self.assertEqual(b"".join(c.data() for c in chunks),
                         stream[:config.PARITY_GROUP_N * ff.CHUNK_PAYLOAD_SIZE])


if __name__ == "__main__":
    unittest.main(verbosity=2)

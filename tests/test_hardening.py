"""test_hardening.py - A8 manifest/envelope hardening tests (self-contained).

Run:  pytest tests\\test_hardening.py -v
Each bad-input case must return ok=False quickly, raise nothing, write nothing,
and never echo the passphrase.
"""
import json
import os
import shutil
import time

import pytest

from video_vault import pipeline

PASS = "correct horse battery staple 7731"
MAX_SECONDS = 60


@pytest.fixture(scope="module")
def encoded(tmp_path_factory):
    root = tmp_path_factory.mktemp("hardening")
    src = root / "data.bin"
    src.write_bytes(os.urandom(20_000))
    enc = pipeline.encode([src], root / "enc", PASS, compress=True)
    return enc


def _decode(video, out_dir, passphrase=PASS, manifest=None):
    t0 = time.time()
    res = pipeline.decode(video, out_dir, passphrase, manifest_path=manifest)
    assert time.time() - t0 < MAX_SECONDS, "decode took too long"
    return res


def _bad_manifest(encoded, tmp_path, **changes):
    m = json.loads(encoded.manifest_path.read_text(encoding="utf-8"))
    m.update(changes)
    path = tmp_path / "bad.manifest.json"
    path.write_text(json.dumps(m), encoding="utf-8")
    return path


def _assert_clean_failure(res, out_dir):
    assert res.ok is False
    assert PASS not in res.message
    assert not out_dir.exists() or not any(out_dir.iterdir()), "output must stay empty"


def test_total_chunks_huge(encoded, tmp_path):
    mp = _bad_manifest(encoded, tmp_path, total_chunks=10**9)
    out = tmp_path / "out"
    _assert_clean_failure(_decode(encoded.master_path, out, manifest=mp), out)


def test_rs_block_not_a_number(encoded, tmp_path):
    mp = _bad_manifest(encoded, tmp_path, rs_block="abc")
    out = tmp_path / "out"
    _assert_clean_failure(_decode(encoded.master_path, out, manifest=mp), out)


def test_black_is_one_not_boolean(encoded, tmp_path):
    mp = _bad_manifest(encoded, tmp_path, black_is_one="yes")
    out = tmp_path / "out"
    _assert_clean_failure(_decode(encoded.master_path, out, manifest=mp), out)


def test_manifest_not_json_object(encoded, tmp_path):
    mp = tmp_path / "list.manifest.json"
    mp.write_text("[1, 2, 3]", encoding="utf-8")
    out = tmp_path / "out"
    _assert_clean_failure(_decode(encoded.master_path, out, manifest=mp), out)


def test_manifest_garbage(encoded, tmp_path):
    mp = tmp_path / "garbage.manifest.json"
    mp.write_bytes(b"\x00\xff not json")
    out = tmp_path / "out"
    _assert_clean_failure(_decode(encoded.master_path, out, manifest=mp), out)


def test_no_manifest_uses_defaults(encoded, tmp_path):
    """No manifest next to the video: defaults apply and the envelope carries the rest."""
    lone = tmp_path / "lonely_video.mkv"
    shutil.copy(encoded.master_path, lone)
    out = tmp_path / "out"
    res = _decode(lone, out)
    assert res.ok, res.message
    assert (out / "data.bin").is_file()


def test_no_manifest_not_a_video(tmp_path):
    fake = tmp_path / "notavideo.mkv"
    fake.write_bytes(b"this is not a video")
    out = tmp_path / "out"
    _assert_clean_failure(_decode(fake, out), out)


def test_wrong_passphrase_leaves_nothing(encoded, tmp_path):
    out = tmp_path / "out"
    wrong = "totally-wrong-pass-4242"
    res = _decode(encoded.master_path, out, passphrase=wrong)
    assert res.ok is False
    assert wrong not in res.message and PASS not in res.message
    assert not out.exists() or not any(out.iterdir())

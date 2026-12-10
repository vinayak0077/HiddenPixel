import json, os, sys, time, types
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

# stub webview
wv = types.ModuleType("webview"); wv.FOLDER_DIALOG = 1; wv.OPEN_DIALOG = 2
sys.modules["webview"] = wv

import pytest
import app

PW = "hunter2-secret-pass"

def install_pipeline(monkeypatch, behaviour):
    pkg = types.ModuleType("video_vault"); pipe = types.ModuleType("video_vault.pipeline")
    pipe.encode = behaviour.get("encode"); pipe.decode = behaviour.get("decode")
    pkg.pipeline = pipe
    monkeypatch.setitem(sys.modules, "video_vault", pkg)
    monkeypatch.setitem(sys.modules, "video_vault.pipeline", pipe)

@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(app, "_validate_location", lambda p: None)
    a = app.Api(); a._location = str(tmp_path / "loc"); os.makedirs(a._location)
    class W:  # window stub
        destroyed = False
        def destroy(self): self.destroyed = True
    a._W = W(); a._set_window(a._W)
    return a

def wait(a):
    for _ in range(200):
        if not a._busy: return
        time.sleep(0.02)
    raise AssertionError("job did not finish")

class Enc:
    def __init__(s, d): s.master_path=Path(d)/"m.mkv"; s.upload_path=Path(d)/"u.mp4"; s.manifest_path=Path(d)/"m.json"; s.frame_count=42; s.file_id="ab"; s.original_sha256="00"
class Dec:
    def __init__(s, ok=True, **k): s.ok=ok; s.message=k.get("message","Restored 2 file(s), SHA-256 verified."); s.missing_chunks=k.get("missing",[]); s.files=k.get("files",["a.txt"]); s.warnings=k.get("warnings",[]); s.output_dir=None

def test_encode_flow_and_no_secret_leak(api, monkeypatch, tmp_path):
    seen = {}
    def enc(inputs, out, pw, compress=True, upload_mode="manual", progress=None, **k):
        seen.update(pw=pw, compress=compress, mode=upload_mode)
        progress("packing", 5, 10); progress("packing", 10, 10)
        progress("some_weird_stage", 1, 2)          # unmapped -> ignored
        progress("rendering frames", 3, 4)
        progress("ffmpeg", 4, 4)
        return Enc(out)
    install_pipeline(monkeypatch, {"encode": enc})
    f = tmp_path / "x.bin"; f.write_bytes(b"x")
    r = api.start_encode([str(f)], PW, "A", False); assert r["ok"], r
    wait(api)
    assert seen == {"pw": PW, "compress": False, "mode": "manual"}
    st = api.get_state(); snap = st["snapshot"]
    assert snap["state"] == "done" and snap["overall_percent"] == 100.0
    assert all(t["state"] == "done" for t in snap["tasks"])
    assert st["outputs"]["files"] == ["m.mkv", "u.mp4", "m.json"]
    assert len(st["created"]) == 1 and os.path.isdir(st["created"][0])
    blob = json.dumps(st) + (Path(os.environ["LOCALAPPDATA"]) / "VideoVault" / "status.json").read_text()
    assert PW not in blob

def test_encode_failure_scrubs_passphrase(api, monkeypatch, tmp_path):
    def enc(*a, progress=None, **k):
        progress("packing", 1, 10)
        raise RuntimeError("age failed using " + PW)
    install_pipeline(monkeypatch, {"encode": enc})
    f = tmp_path / "x.bin"; f.write_bytes(b"x")
    assert api.start_encode([str(f)], PW)["ok"]; wait(api)
    snap = api.get_state()["snapshot"]
    assert snap["state"] == "failed" and PW not in json.dumps(api.get_state())
    assert snap["tasks"][1]["state"] == "failed"      # compression was the current task

def test_decode_damage_reported_and_empty_dir_removed(api, monkeypatch, tmp_path):
    def dec(src, out, pw, progress=None, **k):
        progress("reading frames", 1, 2)
        return Dec(False, message="3 chunk(s) are damaged beyond repair; nothing was written.", missing=[4, 5, 9])
    install_pipeline(monkeypatch, {"decode": dec})
    v = tmp_path / "v.mkv"; v.write_bytes(b"v")
    assert api.start_decode(str(v), PW)["ok"]; wait(api)
    st = api.get_state()
    assert st["snapshot"]["state"] == "failed"
    assert st["snapshot"]["missing_chunks"]["indices"] == [4, 5, 9]
    assert st["created"] == [] and os.listdir(api._location) == []

def test_decode_success(api, monkeypatch, tmp_path):
    def dec(src, out, pw, progress=None, **k):
        progress("unpacking", 0, 1); progress("done", 1, 1)
        Path(out, "a.txt").write_text("hi")
        return Dec(True, warnings=["1 frame repaired"])
    install_pipeline(monkeypatch, {"decode": dec})
    v = tmp_path / "v.mkv"; v.write_bytes(b"v")
    assert api.start_decode(str(v), PW)["ok"]; wait(api)
    st = api.get_state(); assert st["snapshot"]["state"] == "done"
    assert st["snapshot"]["result"]["verified"] is True and st["outputs"]["warnings"] == ["1 frame repaired"]

def test_validation_and_busy(api, monkeypatch, tmp_path):
    gate = []
    def enc(*a, progress=None, **k):
        while not gate: time.sleep(0.01)
        return Enc(a[1])
    install_pipeline(monkeypatch, {"encode": enc})
    f = tmp_path / "x.bin"; f.write_bytes(b"x")
    assert not api.start_encode([], PW)["ok"]
    assert not api.start_encode([str(f)], "")["ok"]
    assert not api.start_encode([str(f)], PW, "B")["ok"]
    assert not api.start_decode("not a link or file", PW)["ok"]
    assert api.start_encode([str(f)], PW)["ok"]
    assert "already running" in api.start_encode([str(f)], PW)["error"]
    assert not api.save()["ok"] and not api.delete_and_exit("DELETE")["ok"]
    gate.append(1); wait(api)

def test_delete_only_ours(api, monkeypatch, tmp_path):
    install_pipeline(monkeypatch, {"encode": lambda i, o, pw, progress=None, **k: Enc(o)})
    f = tmp_path / "x.bin"; f.write_bytes(b"x")
    api.start_encode([str(f)], PW); wait(api)
    mine = api._created[0]
    # a victim folder that something tries to sneak into the list
    victim = tmp_path / "precious"; victim.mkdir(); (victim / "k").write_text("1")
    api._created.append(str(victim))
    assert api.delete_and_exit("nope")["ok"] is False and os.path.isdir(mine)
    r = api.delete_and_exit("DELETE")
    assert not os.path.exists(mine) and victim.exists()
    assert any("not created by this program" in i["result"] for i in r["report"])
    assert r["ok"] is False and api._W.destroyed is False
    api._created.remove(str(victim))
    assert api.delete_and_exit("DELETE")["ok"] and api._W.destroyed


# ---------------------------------------------------------------- YouTube download
def test_ytdlp_cmd_uses_only_the_video_id():
    cmd = app._ytdlp_cmd("yt-dlp", "abcdefghijk", "D")
    assert cmd[-2:] == ["--", "https://www.youtube.com/watch?v=abcdefghijk"]
    assert "--no-playlist" in cmd and "--ignore-config" in cmd

def test_parse_progress():
    assert app._parse_progress("vv:100:1000:NA\n") == (100, 1000)
    assert app._parse_progress("vv:100:NA:2000") == (100, 2000)
    assert app._parse_progress("vv:100:NA:NA") == (100, None)
    assert app._parse_progress("vv:NA:NA:NA") is None
    assert app._parse_progress("[youtube] extracting") is None

@pytest.mark.parametrize("text", [
    "https://www.youtube.com/watch?v=abcdefghijk&t=5s", "https://youtu.be/abcdefghijk?si=x",
    "https://www.youtube.com/shorts/abcdefghijk", "abcdefghijk"])
def test_decode_from_link_downloads_then_decodes_and_cleans_up(api, monkeypatch, tmp_path, text):
    got = {}
    def fake_download(self, vid, dl_dir, st):
        got["vid"] = vid; got["dl_dir"] = dl_dir
        st.start("download"); st.update("download", done=5, total=10); st.complete("download")
        p = Path(dl_dir) / "video.webm"; p.write_bytes(b"v"); return str(p)
    monkeypatch.setattr(app.Api, "_download", fake_download)
    def dec(src, out, pw, progress=None, **k):
        got["src"] = src; got["existed"] = os.path.isfile(src)
        progress("reading frames", 1, 2); Path(out, "a.txt").write_text("hi")
        return Dec(True)
    install_pipeline(monkeypatch, {"decode": dec})
    assert api.start_decode(text, PW)["ok"]; wait(api)
    assert got["vid"] == "abcdefghijk" and got["existed"] and got["src"].endswith("video.webm")
    snap = api.get_state()["snapshot"]
    assert snap["state"] == "done" and snap["tasks"][0]["key"] == "download"
    assert not os.path.exists(got["dl_dir"])                       # download removed
    assert [p for p in os.listdir(api._location) if p.startswith("vv_dl_")] == []

def test_download_failure_is_reported_and_cleaned(api, monkeypatch):
    def bad(self, vid, dl_dir, st): raise RuntimeError("Download failed: HTTP 403")
    monkeypatch.setattr(app.Api, "_download", bad)
    install_pipeline(monkeypatch, {"decode": lambda *a, **k: Dec(True)})
    assert api.start_decode("abcdefghijk", PW)["ok"]; wait(api)
    snap = api.get_state()["snapshot"]
    assert snap["state"] == "failed" and snap["tasks"][0]["state"] == "failed"
    assert os.listdir(api._location) == []

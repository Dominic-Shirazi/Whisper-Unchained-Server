"""Tests for the OpenAI-compatible routes, auth, and /health
(contract: WhisperRemote contracts/01-transcription-api.md).

The real Whisper model never loads: faster_whisper.WhisperModel is swapped for a
fake before the API module imports, so these run in a second with no GPU.

    .venv\\Scripts\\python.exe -m pytest tests -q
"""
import io
import os
import sys
import types
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

CALLS = []  # every model.transcribe() call: (path, kwargs)


class FakeWhisperModel:
    def __init__(self, *a, **kw):
        pass

    def transcribe(self, path, **kwargs):
        CALLS.append((path, kwargs))
        seg = SimpleNamespace(start=0.0, end=1.2, text=" hello lesley",
                              avg_logprob=-0.2, no_speech_prob=0.01,
                              compression_ratio=1.1)
        return iter([seg]), SimpleNamespace(language="en", duration=1.2,
                                            language_probability=0.99)


fake_fw = types.ModuleType("faster_whisper")
fake_fw.WhisperModel = FakeWhisperModel
sys.modules["faster_whisper"] = fake_fw

from fastapi.testclient import TestClient  # noqa: E402

import api.whisper_api as wa  # noqa: E402

# The real fast-path layer, saved before the autouse fixture stubs it out.
REAL_PROCESS = wa.process_transcribed_text

KEY = "wr_sec_test_key_123"


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    CALLS.clear()
    monkeypatch.setattr(wa, "DENOISE_ENABLED", False)
    monkeypatch.setattr(wa, "WHISPER_API_KEY", "")
    # The developer's real .env must not decide test outcomes.
    monkeypatch.setattr(wa, "API_KEY_REQUIRED", True)
    monkeypatch.setattr(wa, "CLEANUP_ALWAYS", False)
    monkeypatch.setattr(wa, "REMOVE_FILLERS", False)
    monkeypatch.setattr(wa, "HOTWORDS", "Lesley, Ame")
    # No corpus files or log lines from tests.
    monkeypatch.setattr(wa, "_archive_audio", lambda *a, **k: None)
    monkeypatch.setattr(wa, "_log_transcript", lambda *a, **k: None)
    # Stand-in for the fast-path layer, so tests can see whether it ran.
    monkeypatch.setattr(wa, "process_transcribed_text", lambda t: t.upper())
    # Every test must clean up its temp upload.
    # (in api/ itself: vocab_file points TEMP_DIR at its own temp folder)
    temp_dir = wa.TEMP_DIR
    before = set(os.listdir(temp_dir))
    yield
    leaked = set(os.listdir(temp_dir)) - before
    assert not leaked, f"temp files left behind: {leaked}"


client = TestClient(wa.app)


def _post(data=None, headers=None, with_file=True, path="/dictate/v1/audio/transcriptions"):
    """Defaults to the DICTATION address: most tests here are about dictation.
    The plain OpenAI address is tested with path=PLAIN."""
    files = {"file": ("clip.wav", io.BytesIO(b"RIFF....WAVE"), "audio/wav")} if with_file else None
    return client.post(path, data=data or {}, files=files, headers=headers)


PLAIN = "/v1/audio/transcriptions"


# --- /v1/audio/transcriptions -------------------------------------------------

def test_json_default_runs_full_processing():
    r = _post()
    assert r.status_code == 200
    assert r.json() == {"text": "HELLO LESLEY"}


def test_openai_address_is_a_plain_transcription_by_default(monkeypatch):
    calls = []
    monkeypatch.setattr(wa, "_archive_audio", lambda *a, **k: calls.append("archive") or "")
    monkeypatch.setattr(wa, "_log_transcript", lambda *a, **k: calls.append("log"))
    monkeypatch.setattr(wa, "CLEANUP_ALWAYS", True)
    r = _post(path=PLAIN)
    assert r.json() == {"text": "hello lesley"}          # no corrections, no cleanup
    assert calls == []                                    # not a dictation: not logged
    # Asking for dictation still works (the phone app always says what it wants).
    assert _post({"processing": "full", "cleanup": "off"}, path=PLAIN).json() ==         {"text": "HELLO LESLEY"}
    assert calls == ["archive", "log"]


def test_dictation_address_models_list():
    assert client.get("/dictate/v1/models").json() == client.get("/v1/models").json()


def test_raw_processing_skips_fast_path():
    r = _post({"processing": "raw"})
    assert r.json() == {"text": "hello lesley"}


def test_file_source_stays_out_of_corpus_and_log(monkeypatch):
    calls = []
    monkeypatch.setattr(wa, "_archive_audio", lambda *a, **k: calls.append("archive") or "")
    monkeypatch.setattr(wa, "_log_transcript", lambda *a, **k: calls.append("log"))
    r = _post({"processing": "raw", "source": "file", "response_format": "verbose_json"})
    assert r.status_code == 200 and r.json()["segments"] and calls == []
    _post({"processing": "raw"})                       # a dictation is still kept
    assert calls == ["archive", "log"]


def test_text_format_is_plain():
    r = _post({"response_format": "text"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text == "HELLO LESLEY"


def test_verbose_json_shape():
    r = _post({"response_format": "verbose_json"})
    body = r.json()
    assert body["task"] == "transcribe"
    assert body["language"] == "en"
    assert body["text"] == "HELLO LESLEY"
    assert body["raw_text"] == "hello lesley"
    assert body["model"] == wa.MODEL_SIZE
    assert body["segments"][0]["text"] == " hello lesley"
    assert set(body["segments"][0]) >= {"id", "start", "end", "text", "avg_logprob", "no_speech_prob"}


def test_openai_fields_accepted_and_model_ignored():
    r = _post({"model": "whisper-1", "temperature": "0.2"})
    assert r.status_code == 200


def test_prompt_merges_with_server_vocab_server_first():
    _post({"prompt": "Kubernetes, Lesley, Ollama"})
    hotwords = CALLS[-1][1]["hotwords"]
    assert hotwords == "Lesley, Ame, Kubernetes, Ollama"


def test_no_prompt_uses_server_vocab_only():
    _post()
    assert CALLS[-1][1]["hotwords"] == "Lesley, Ame"


def test_language_passed_through():
    _post({"language": "en"})
    assert CALLS[-1][1]["language"] == "en"
    _post()
    assert CALLS[-1][1]["language"] is None


@pytest.mark.parametrize("data,code", [
    ({"response_format": "srt"}, "invalid_response_format"),
    ({"processing": "fancy"}, "invalid_processing"),
])
def test_bad_params_400_openai_shape(data, code):
    r = _post(data)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == code


def test_missing_file_400():
    r = _post(with_file=False)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "missing_file"


def test_model_not_loaded_503_with_retry_after(monkeypatch):
    monkeypatch.setattr(wa, "model", None)
    r = _post()
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "model_unavailable"
    assert r.headers["retry-after"] == "30"


def test_pipeline_crash_500_openai_shape(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("cuda fell over")
    monkeypatch.setattr(wa, "_run_pipeline", boom)
    r = _post()
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "server_error"


def test_upload_name_cannot_escape_temp_dir():
    files = {"file": ("..\\..\\evil.wav", io.BytesIO(b"x"), "audio/wav")}
    client.post("/v1/audio/transcriptions", files=files)
    saved = CALLS[-1][0]
    assert os.path.dirname(os.path.abspath(saved)) == os.path.abspath(wa.TEMP_DIR)


# --- legacy /transcribe unchanged -----------------------------------------------

def test_legacy_transcribe_shape_unchanged():
    files = {"file": ("clip.wav", io.BytesIO(b"x"), "audio/wav")}
    r = client.post("/transcribe", files=files)
    assert r.status_code == 200
    assert r.json() == {"text": "HELLO LESLEY", "language": "en", "duration": 1.2}
    assert CALLS[-1][1]["hotwords"] == "Lesley, Ame"


# --- /v1/models, /health ------------------------------------------------------

def test_models_lists_loaded_model():
    body = client.get("/v1/models").json()
    assert body["object"] == "list"
    assert body["data"][0]["id"] == wa.MODEL_SIZE


def test_health_stable_fields():
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["api_version"] == 1
    assert body["auth_required"] is False
    assert body["model"] == wa.MODEL_SIZE


def test_health_reports_error_when_model_missing(monkeypatch):
    monkeypatch.setattr(wa, "model", None)
    assert client.get("/health").json()["status"] == "error"


# --- auth -------------------------------------------------------------------

@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(wa, "WHISPER_API_KEY", KEY)


def test_health_open_even_with_auth(auth_on):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["auth_required"] is True


@pytest.mark.parametrize("headers", [
    None,
    {"Authorization": "Bearer wrong"},
    {"Authorization": KEY},                 # missing scheme
    {"Authorization": f"Basic {KEY}"},      # wrong scheme
])
def test_bad_or_missing_key_401(auth_on, headers):
    r = _post(headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"
    assert CALLS == []  # rejected before any GPU work


def test_good_key_passes(auth_on):
    r = _post(headers={"Authorization": f"Bearer {KEY}"})
    assert r.status_code == 200
    assert client.get("/v1/models", headers={"Authorization": f"bearer {KEY}"}).status_code == 200


def test_auth_covers_legacy_and_models(auth_on):
    files = {"file": ("clip.wav", io.BytesIO(b"x"), "audio/wav")}
    assert client.post("/transcribe", files=files).status_code == 401
    assert client.get("/v1/models").status_code == 401
    assert client.post("/warmup").status_code == 401


# --- filler removal (REMOVE_FILLERS) ----------------------------------------

@pytest.fixture
def um_audio(monkeypatch):
    """Whisper 'hears' a filler; capture what gets logged."""
    real = wa._decode

    def decode(path, prompt=None, language=None):
        r = real(path, prompt=prompt, language=language)
        r["text"] = r["raw_text"] = "Um, hello, uh, there."
        return r
    monkeypatch.setattr(wa, "_decode", decode)
    monkeypatch.setattr(wa, "process_transcribed_text", lambda t: t)
    logged = {}
    monkeypatch.setattr(wa, "_log_transcript",
                        lambda *a, **k: logged.update(final=a[1], fillers=k.get("fillers")))
    return logged


def test_fillers_kept_when_off(um_audio):
    assert _post().json()["text"] == "Um, hello, uh, there."


def test_fillers_removed_and_logged_when_on(um_audio, monkeypatch):
    monkeypatch.setattr(wa, "REMOVE_FILLERS", True)
    assert _post().json()["text"] == "Hello there."
    assert [w.lower() for w in um_audio["fillers"]] == ["um", "uh"]


def test_raw_processing_keeps_fillers_even_when_on(um_audio, monkeypatch):
    monkeypatch.setattr(wa, "REMOVE_FILLERS", True)
    assert _post({"processing": "raw"}).json()["text"] == "Um, hello, uh, there."


# --- name corrections (server) ---------------------------------------------------

def test_name_corrections_literal_and_whole_word(monkeypatch):
    monkeypatch.setitem(wa.CONFIG, "name_corrections",
                        {"Leslie": "Lesley", "St. Louis": "Saint Louis", "C++": "C plus plus"})
    monkeypatch.setitem(wa.CONFIG, "trigger_phrases", [])     # no triggers at all
    out = REAL_PROCESS("leslie flew to St. Louis to teach C++. Lesliex stays. StX Louis stays.")
    assert out == "Lesley flew to Saint Louis to teach C plus plus. Lesliex stays. StX Louis stays."


# --- shared vocabulary (GET/POST /v1/vocabulary) ------------------------------

@pytest.fixture
def vocab_file(tmp_path, monkeypatch):
    """Point the server's word lists at a temp file (never the real one)."""
    import json as _json
    p = tmp_path / "processing_config.json"
    p.write_text(_json.dumps({"vocabulary": ["Ollama"], "name_corrections": {"Leslie": "Lesley"},
                              "trigger_patterns": ["keep me"], "_comment": "keep",
                              "trigger_phrases": [{"phrase": "Jarvis", "action": "edit"}]}),
                 encoding="utf-8")
    monkeypatch.setattr(wa, "_CONFIG_PATH", str(p))
    monkeypatch.setattr(wa, "TEMP_DIR", str(tmp_path))
    monkeypatch.setattr(wa, "_config_seen_mtime", None)   # force a reload from the temp file
    monkeypatch.setattr(wa, "CONFIG", wa.CONFIG)
    monkeypatch.setattr(wa, "HOTWORDS", wa.HOTWORDS)
    yield p
    import shutil as _shutil
    _shutil.rmtree(tmp_path / "word_list_backups", ignore_errors=True)


def test_get_vocabulary(vocab_file):
    body = client.get("/v1/vocabulary").json()
    assert body["vocabulary"] == ["Ollama"]
    assert body["from_name_corrections"] == ["Lesley"]
    assert body["name_corrections"] == {"Leslie": "Lesley"}
    assert body["max_chars"] == 540 and body["chars"] == len("Ollama, Lesley")


def test_post_vocabulary_adds_dedupes_and_persists(vocab_file):
    import json as _json
    r = client.post("/v1/vocabulary", json={"add": ["Kubernetes", "ollama", "lesley", "Kubernetes"]})
    assert r.status_code == 200
    assert r.json()["added"] == ["Kubernetes"]
    on_disk = _json.loads(vocab_file.read_text(encoding="utf-8"))
    assert on_disk["vocabulary"] == ["Ollama", "Kubernetes"]
    assert on_disk["trigger_patterns"] == ["keep me"] and on_disk["_comment"] == "keep"
    assert on_disk["trigger_phrases"] == [{"phrase": "Jarvis", "action": "edit"}]
    assert "Kubernetes" in wa.HOTWORDS          # live, no restart
    assert wa._trigger_fired("notes. Jarvis tidy it")   # reloaded config keeps the phrases


@pytest.mark.parametrize("bad", [{"add": []}, {}, {"add": ["x" * 61]}, {"add": ["a, b"]},
                                 {"add": ["w%d" % i for i in range(51)]}])
def test_post_vocabulary_rejects_bad_input(vocab_file, bad):
    r = client.post("/v1/vocabulary", json=bad)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_vocabulary"


def test_post_vocabulary_removes_and_backs_up(vocab_file):
    import json as _json
    r = client.post("/v1/vocabulary", json={"remove": ["OLLAMA"], "add": ["Ollama2"]})
    assert r.status_code == 200
    assert r.json()["removed"] == ["Ollama"] and r.json()["added"] == ["Ollama2"]
    on_disk = _json.loads(vocab_file.read_text(encoding="utf-8"))
    assert on_disk["vocabulary"] == ["Ollama2"] and on_disk["_comment"] == "keep"
    backups = list((vocab_file.parent / "word_list_backups").iterdir())
    assert len(backups) == 1
    assert _json.loads(backups[0].read_text(encoding="utf-8"))["vocabulary"] == ["Ollama"]


def test_adding_only_makes_no_backup(vocab_file):
    client.post("/v1/vocabulary", json={"add": ["Tailscale"]})
    assert not (vocab_file.parent / "word_list_backups").exists()


def test_name_corrections_set_change_remove(vocab_file):
    import json as _json
    r = client.post("/v1/name_corrections", json={"set": {"Corey": "Cory"}})
    assert r.status_code == 200 and r.json()["changed"] == {"Corey": "Cory"}
    assert r.json()["name_corrections"] == {"Leslie": "Lesley", "Corey": "Cory"}
    assert "Cory" in wa.HOTWORDS                      # live, no restart
    # Same "heard as" in another case replaces it, keeping its place.
    r = client.post("/v1/name_corrections", json={"set": {"leslie": "Lezlie"}})
    assert list(r.json()["name_corrections"].items()) == [("leslie", "Lezlie"), ("Corey", "Cory")]
    r = client.post("/v1/name_corrections", json={"remove": ["COREY"]})
    assert r.json()["removed"] == ["Corey"]
    on_disk = _json.loads(vocab_file.read_text(encoding="utf-8"))
    assert on_disk["name_corrections"] == {"leslie": "Lezlie"}
    assert on_disk["trigger_patterns"] == ["keep me"]
    assert on_disk["trigger_phrases"] == [{"phrase": "Jarvis", "action": "edit"}]
    assert len(list((vocab_file.parent / "word_list_backups").iterdir())) == 2


def test_name_corrections_resend_is_harmless(vocab_file):
    r = client.post("/v1/name_corrections", json={"set": {"Leslie": "Lesley"}})
    assert r.status_code == 200 and r.json()["changed"] == {}


@pytest.mark.parametrize("bad", [{}, {"set": {}}, {"set": {"a": "b"}}, {"set": {"Corey": ""}},
                                 {"set": {"Corey, Jr": "Cory"}}, {"set": {"Corey": "x" * 201}},
                                 {"set": {"Cory": "Cory"}},
                                 {"set": {"Corey": "Cory", "corey": "Kori"}},
                                 {"set": {"w%d" % i: "x" for i in range(51)}}])
def test_name_corrections_reject_bad_input(vocab_file, bad):
    r = client.post("/v1/name_corrections", json=bad)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_name_corrections"


def test_name_corrections_need_key_when_auth_on(vocab_file, monkeypatch):
    monkeypatch.setattr(wa, "WHISPER_API_KEY", KEY)
    assert client.post("/v1/name_corrections", json={"set": {"Corey": "Cory"}}).status_code == 401


def test_vocabulary_needs_key_when_auth_on(vocab_file, monkeypatch):
    monkeypatch.setattr(wa, "WHISPER_API_KEY", KEY)
    assert client.get("/v1/vocabulary").status_code == 401
    assert client.post("/v1/vocabulary", json={"add": ["x"]}).status_code == 401


def test_external_edit_reloads_without_restart(vocab_file):
    import json as _json, os as _os, time as _time
    client.get("/v1/vocabulary")                       # load the temp file
    data = _json.loads(vocab_file.read_text(encoding="utf-8"))
    data["vocabulary"].append("Tailscale")
    vocab_file.write_text(_json.dumps(data), encoding="utf-8")
    _os.utime(vocab_file, (_time.time() + 5, _time.time() + 5))  # make sure mtime moves
    assert "Tailscale" in client.get("/v1/vocabulary").json()["vocabulary"]


def test_prompt_merge_is_case_insensitive(monkeypatch):
    monkeypatch.setattr(wa, "HOTWORDS", "Ollama, Lesley")
    assert wa._merge_hotwords("ollama, Kubernetes, LESLEY") == "Ollama, Lesley, Kubernetes"


# --- dictation cleanup in the pipeline -------------------------------------------

@pytest.fixture
def llm(monkeypatch):
    """Fake edit backend: records what it was sent, answers 'CLEANED'."""
    calls = []

    def fake(system_prompt, user_prompt, fallback, **kw):
        calls.append((system_prompt, user_prompt))
        return "CLEANED", True
    monkeypatch.setattr(wa, "_call_edit_llm", fake)
    monkeypatch.setattr(wa, "process_transcribed_text", lambda t: t)
    return calls


def test_cleanup_off_by_default(llm):
    assert _post().json()["text"] == "hello lesley"
    assert llm == []


def test_processing_clean_runs_cleanup(llm):
    assert _post({"processing": "clean"}).json()["text"] == "CLEANED"
    system, user = llm[0]
    assert user == "<dictation>\nhello lesley\n</dictation>"
    assert "Style rules" in system


def test_cleanup_always_applies_to_full_not_raw(llm, monkeypatch):
    monkeypatch.setattr(wa, "CLEANUP_ALWAYS", True)
    assert _post().json()["text"] == "CLEANED"
    assert _post({"processing": "raw"}).json()["text"] == "hello lesley"
    assert len(llm) == 1


def test_cleanup_skipped_when_trigger_fired(llm, monkeypatch):
    monkeypatch.setattr(wa, "CLEANUP_ALWAYS", True)
    monkeypatch.setattr(wa, "_trigger_fired", lambda t: True)
    _post({"processing": "clean"})
    assert llm == []


def test_cleanup_style_override_and_validation(llm):
    _post({"processing": "clean", "cleanup_rewrite": "polish", "cleanup_emoji": "on"})
    import api.cleanup as c
    assert c.PROMPT["style"]["rewrite"]["polish"] in llm[0][0]
    r = _post({"processing": "clean", "cleanup_rewrite": "pirate"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_cleanup_option"


def test_cleanup_failure_returns_dictation(monkeypatch):
    monkeypatch.setattr(wa, "_call_edit_llm", lambda s, u, fallback, **kw: (fallback, False))
    monkeypatch.setattr(wa, "process_transcribed_text", lambda t: t)
    assert _post({"processing": "clean"}).json()["text"] == "hello lesley"


def test_trigger_detection_uses_config(monkeypatch):
    # A file from before trigger_phrases: the regex lists still work.
    monkeypatch.delitem(wa.CONFIG, "trigger_phrases", raising=False)
    monkeypatch.setitem(wa.CONFIG, "trigger_patterns", [r"prompt\s*ai", r"end\s*prompt"])
    monkeypatch.setitem(wa.CONFIG, "roast_trigger_patterns", [r"prompt\W*roast"])   # ignored now
    # This PC's own custom triggers (Mean mode from the library says "prompt
    # roast") must not decide the result.
    monkeypatch.setitem(wa.CONFIG, "custom_triggers", [])
    assert wa._trigger_fired("fix this. prompt AI make it formal")
    assert not wa._trigger_fired("a prompt answer")
    assert not wa._trigger_fired("keep this end prompt")   # a terminator alone isn't a command
    assert not wa._trigger_fired("my take. prompt roast")  # mean mode is not built in any more


def test_trigger_phrases_win_over_legacy_lists(monkeypatch):
    monkeypatch.setitem(wa.CONFIG, "trigger_patterns", [r"prompt\s*ai"])
    monkeypatch.setitem(wa.CONFIG, "trigger_phrases", [{"phrase": "Jarvis", "action": "edit"},
                                                       {"phrase": "roast him", "action": "mean"}])
    assert wa._trigger_fired("Jarvis, make it formal")
    assert not wa._trigger_fired("so roast him")           # a leftover "mean" row does nothing
    assert not wa._trigger_fired("prompt AI make it formal")


def test_custom_phrases_route_on_the_server(monkeypatch):
    sent = []
    monkeypatch.setattr(wa, "_call_edit_llm", lambda s, u, fallback, **kw: (sent.append(u) or "EDITED", True))
    monkeypatch.setitem(wa.CONFIG, "name_corrections", {})
    monkeypatch.setitem(wa.CONFIG, "custom_triggers", [])
    monkeypatch.setitem(wa.CONFIG, "trigger_phrases", [
        {"phrase": "Jarvis", "action": "edit"}, {"phrase": "over and out", "action": "end"},
        {"phrase": "Jarvis roast", "action": "mean"}])
    assert REAL_PROCESS("Lunch at noon. Jarvis, make it formal over and out.") == "EDITED"
    assert sent[-1] == "Editing instruction: make it formal\n\nText to edit:\nLunch at noon"
    # The leftover "mean" row is skipped, and there is no roast safety net: a
    # spoken "roast this guy" is an ordinary instruction for the editor.
    assert REAL_PROCESS("my take. Jarvis, roast this guy") == "EDITED"
    assert sent[-1] == "Editing instruction: roast this guy\n\nText to edit:\nmy take"
    assert REAL_PROCESS("prompt AI do it") == "prompt AI do it"     # renamed away: plain text


# --- soft pause (POST /v1/pause, /v1/resume) --------------------------------------

class _FakeCt2:
    def __init__(self):
        self.model_is_loaded = True
        self.calls = []

    def unload_model(self, to_cpu=False):
        self.calls.append(("unload", to_cpu))
        self.model_is_loaded = False

    def load_model(self):
        self.calls.append(("load",))
        self.model_is_loaded = True


@pytest.fixture
def ct2(monkeypatch):
    fake = _FakeCt2()
    monkeypatch.setattr(wa.model, "model", fake, raising=False)
    monkeypatch.setattr(wa, "DEVICE", "cuda")  # not whatever this test PC has
    monkeypatch.setitem(wa.PAUSE, "paused", False)
    monkeypatch.setitem(wa.PAUSE, "reason", None)
    yield fake
    wa.PAUSE.update(paused=False, reason=None, since=None)


def test_pause_drops_the_model_completely_and_refuses_dictation(ct2):
    r = client.post("/v1/pause", json={"reason": "game"})
    assert r.json() == {"status": "paused", "paused_reason": "game"}
    assert ct2.calls == [("unload", False)]    # dropped, not parked in normal RAM
    h = client.get("/health").json()
    assert h["status"] == "paused" and h["paused_reason"] == "game"
    r = _post()
    assert r.status_code == 503 and r.json()["error"]["code"] == "server_paused"
    assert "gaming" in r.json()["error"]["message"]
    files = {"file": ("clip.wav", io.BytesIO(b"x"), "audio/wav")}
    assert client.post("/transcribe", files=files).status_code == 503
    assert CALLS == []                     # nothing reached Whisper


def test_resume_reloads_and_dictation_works(ct2):
    client.post("/v1/pause", json={})
    assert client.post("/v1/resume").json() == {"status": "ok"}
    assert ct2.calls[-1] == ("load",)
    assert client.get("/health").json()["status"] == "ok"
    assert _post().status_code == 200


def test_pause_default_reason_and_bad_reason(ct2):
    assert client.post("/v1/pause").json()["paused_reason"] == "user"
    assert client.post("/v1/pause", json={"reason": "nap"}).status_code == 400


def test_pause_needs_key_when_auth_on(ct2, monkeypatch):
    monkeypatch.setattr(wa, "WHISPER_API_KEY", KEY)
    assert client.post("/v1/pause").status_code == 401


def test_pause_on_processor_keeps_model_and_still_refuses(ct2, monkeypatch):
    # No GPU (AMD/Intel/CPU-only PC): Game mode must be harmless -- nothing to
    # unload -- but dictation is still refused while paused, then works again.
    monkeypatch.setattr(wa, "DEVICE", "cpu")
    assert client.post("/v1/pause", json={"reason": "game"}).json()["status"] == "paused"
    assert ct2.calls == [] and ct2.model_is_loaded
    assert _post().status_code == 503
    assert client.post("/v1/resume").json() == {"status": "ok"}
    assert ct2.calls == []
    assert _post().status_code == 200


# --- device in /health (no-GPU fallback) ---------------------------------------

def test_health_reports_cpu_fallback(monkeypatch):
    monkeypatch.setattr(wa, "DEVICE", "cpu")
    monkeypatch.setattr(wa, "COMPUTE_TYPE", "int8")
    monkeypatch.setattr(wa, "DEVICE_INFO", {
        "requested_device": "cuda", "fallback": "no NVIDIA GPU found", "cpu_threads": 4})
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert (body["device"], body["compute_type"], body["device_requested"],
            body["device_fallback"], body["cpu_threads"]) == (
        "cpu", "int8", "cuda", "no NVIDIA GPU found", 4)


def test_health_device_details_only_with_the_key(auth_on, monkeypatch):
    monkeypatch.setattr(wa, "DEVICE_INFO", {"requested_device": "auto", "fallback": "x"})
    assert "device_fallback" not in client.get("/health").json()
    bad = client.get("/health", headers={"Authorization": "Bearer nope"}).json()
    assert "device_fallback" not in bad
    good = client.get("/health", headers={"Authorization": f"Bearer {KEY}"}).json()
    assert good["device_fallback"] == "x" and "device" in good


# --- hint-list echo (2026-11-10) ------------------------------------------------

def _seg(start, end, text):
    return SimpleNamespace(start=start, end=end, text=text)


HINTS = "Qwen, Ollama, Lesley, Ame, Sara, Cory"


def test_hint_list_echo_past_the_audio_end_is_dropped():
    # The real case: 36.5 s clip, echo timed to 65.3 s.
    echo = _seg(35.4, 65.3, " Ollama, Lesley, Ame, Sara, Lesley, Ame, Sara, Lesley.")
    assert wa._is_hint_echo(echo, HINTS, 36.5)


def test_names_said_inside_the_audio_are_kept():
    assert not wa._is_hint_echo(_seg(2.0, 3.1, " Lesley, Sara."), HINTS, 4.0)


def test_real_words_past_the_end_are_kept():
    # Ends past the audio, but has words that aren't hints: not an echo.
    assert not wa._is_hint_echo(_seg(30.0, 60.0, " Tell Lesley the plan."), HINTS, 31.0)


def test_no_hints_means_nothing_is_dropped():
    assert not wa._is_hint_echo(_seg(30.0, 60.0, " Lesley."), None, 31.0)


def test_hint_echo_squeezed_into_the_last_tenth_of_a_second_is_dropped():
    # Second real case: 31.9 s clip, echo timed 31.8-31.9 s (10 words in 0.1 s).
    echo = _seg(31.8, 31.9, " Ollama, Lesley, Ame, Sara, Lesley, Ame, Sara, Lesley, Ame, Sara,")
    assert wa._is_hint_echo(echo, HINTS, 31.9)


def test_a_name_called_twice_is_kept():
    assert not wa._is_hint_echo(_seg(1.0, 2.0, " Sara, Sara!"), HINTS, 3.0)


# --- security (2026-11-10 review) --------------------------------------------------

@pytest.mark.parametrize("name", ["..\..\evil.txt", "../../evil.txt", "C:\evil.txt",
                                  "sub/..\..\evil.txt"])
@pytest.mark.parametrize("route", ["/transcribe", "/v1/audio/transcriptions",
                                   "/transcribe_time_stamped", "/transcribe_words"])
def test_upload_names_cannot_leave_the_temp_folder(route, name, tmp_path, monkeypatch):
    seen = []
    real = wa.model.transcribe
    def fake(p, **k):
        seen.append(p)
        segs, info = real(p, **k)
        segs = list(segs)
        for sgm in segs:
            sgm.words = []
        return iter(segs), info
    monkeypatch.setattr(wa.model, "transcribe", fake)
    r = client.post(route, files={"file": (name, io.BytesIO(b"RIFF....WAVE"), "audio/wav")})
    assert r.status_code == 200
    path = os.path.abspath(seen[-1])
    assert os.path.dirname(path) == os.path.abspath(wa.TEMP_DIR)
    assert "evil.txt" in os.path.basename(path) and ".." not in os.path.basename(path)


@pytest.mark.parametrize("route", ["/transcribe", "/v1/audio/transcriptions",
                                   "/transcribe_time_stamped", "/transcribe_words"])
def test_oversized_uploads_are_refused_and_not_kept(route, monkeypatch):
    monkeypatch.setattr(wa, "MAX_UPLOAD_BYTES", 10)
    r = client.post(route, files={"file": ("big.wav", io.BytesIO(b"x" * 5000), "audio/wav")})
    assert r.status_code == 413


def test_requests_from_web_pages_are_refused(monkeypatch):
    r = client.post("/v1/pause", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "origin_not_allowed"
    monkeypatch.setattr(wa, "ALLOWED_ORIGINS", {"http://localhost:3000"})
    assert client.get("/health", headers={"Origin": "http://localhost:3000"}).status_code == 200


def test_health_names_no_internal_addresses(monkeypatch):
    body = client.get("/health").json()
    assert "edit_endpoint" not in body
    monkeypatch.setattr(wa, "WHISPER_API_KEY", KEY)
    body = client.get("/health").json()
    assert set(body) == {"status", "paused_reason", "api_version", "auth_required", "model",
                         "cleanup_always"}


def test_errors_dont_leak_internals(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("C:\secret\path exploded")
    monkeypatch.setattr(wa.model, "transcribe", boom)
    r = client.post("/transcribe_words", files={"file": ("a.wav", io.BytesIO(b"RIFF"), "audio/wav")})
    assert r.status_code == 500 and "secret" not in r.text


def test_declared_oversize_is_refused_before_reading():
    r = client.post("/transcribe", content=b"x", headers={
        "content-length": str(wa.MAX_UPLOAD_BYTES + 5 * 1024 * 1024),
        "content-type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413


def test_key_can_stay_saved_but_not_required(monkeypatch):
    monkeypatch.setattr(wa, "WHISPER_API_KEY", KEY)
    assert _post().status_code == 401
    monkeypatch.setattr(wa, "API_KEY_REQUIRED", False)
    assert _post().status_code == 200                                   # no key: fine
    assert _post(headers={"Authorization": "Bearer " + KEY}).status_code == 200  # key: ignored
    assert client.get("/health").json()["auth_required"] is False


# --- the trigger field, and processing=mean from older phone builds -------------------

TICKET = {"id": "ticket", "name": "Bug ticket", "phrases": ["ticket this"],
          "prompt": "Rewrite the text as a bug ticket."}
MEAN_MODE = {"id": "mean-mode", "name": "Mean mode", "phrases": ["prompt roast"],
             "prompt": "Rewrite the text as a cutting comeback.", "temperature": 0.8}


@pytest.fixture
def custom(monkeypatch):
    """The real fast-path layer with two custom triggers saved and a fake LLM.
    Returns (sent, logged): the LLM requests and the fastpath log lines."""
    sent, logged = [], []

    def fake(system, user, fallback, temperature=0.2, **kw):
        sent.append({"system": system, "user": user, "temperature": temperature})
        return "RESULT", True
    monkeypatch.setattr(wa, "_call_edit_llm", fake)
    monkeypatch.setattr(wa, "_fastlog", logged.append)
    monkeypatch.setattr(wa, "_reload_config_if_changed", lambda: None)
    monkeypatch.setattr(wa, "process_transcribed_text", REAL_PROCESS)
    monkeypatch.setitem(wa.CONFIG, "name_corrections", {})
    monkeypatch.setitem(wa.CONFIG, "vocabulary", [])
    monkeypatch.setitem(wa.CONFIG, "trigger_phrases", [{"phrase": "prompt AI", "action": "edit"}])
    monkeypatch.setitem(wa.CONFIG, "custom_triggers", [dict(TICKET), dict(MEAN_MODE)])
    return sent, logged


def test_trigger_field_applies_that_trigger_to_the_whole_dictation(custom, monkeypatch):
    sent, _logged = custom
    monkeypatch.setattr(wa, "CLEANUP_ALWAYS", True)
    monkeypatch.setattr(wa, "_clean_dictation", lambda t, s: ("CLEANED", True))
    r = _post({"trigger": "ticket"})
    assert r.status_code == 200 and r.json() == {"text": "RESULT"}    # and no cleanup pass after it
    assert len(sent) == 1 and sent[0]["user"] == "<text>\nhello lesley\n</text>"
    assert sent[0]["system"].startswith("Rewrite the text as a bug ticket.")
    # The plain OpenAI address: asking for a trigger is asking for a dictation.
    assert _post({"trigger": " Ticket "}, path=PLAIN).json() == {"text": "RESULT"}
    assert _post({"processing": "clean", "trigger": "ticket"}).json() == {"text": "RESULT"}


def test_trigger_field_unknown_or_switched_off_is_ignored(custom, monkeypatch):
    sent, logged = custom
    r = _post({"trigger": "no-such-trigger"})
    assert r.status_code == 200 and r.json() == {"text": "hello lesley"}     # a plain dictation
    assert sent == [] and len(logged) == 1 and "no-such-trigger" in logged[0]
    monkeypatch.setitem(wa.CONFIG, "custom_triggers", [dict(TICKET, enabled=False)])
    assert _post({"trigger": "ticket"}).json() == {"text": "hello lesley"}
    assert sent == [] and len(logged) == 2
    # Processed as "full": this PC's cleanup still runs when it is on.
    monkeypatch.setattr(wa, "CLEANUP_ALWAYS", True)
    monkeypatch.setattr(wa, "_clean_dictation", lambda t, s: ("CLEANED", True))
    assert _post({"trigger": "no-such-trigger"}).json() == {"text": "CLEANED"}


def test_trigger_field_is_ignored_for_raw(custom):
    sent, logged = custom
    assert _post({"processing": "raw", "trigger": "ticket"}).json() == {"text": "hello lesley"}
    assert sent == [] and logged == []


def test_a_spoken_trigger_wins_over_the_trigger_field(custom, monkeypatch):
    sent, _logged = custom
    spoken = {"id": "spoken", "name": "Spoken", "phrases": ["lesley"],
              "prompt": "Rewrite the text as a poem."}
    monkeypatch.setitem(wa.CONFIG, "custom_triggers", [dict(TICKET), spoken])
    assert _post({"trigger": "ticket"}).json() == {"text": "RESULT"}
    assert len(sent) == 1 and sent[0]["system"].startswith("Rewrite the text as a poem.")
    assert sent[0]["user"] == "<text>\nhello\n</text>"


def test_processing_mean_is_the_mean_mode_trigger_when_it_is_installed(custom):
    # Older phone builds send processing=mean for their Mean tone.
    sent, logged = custom
    r = _post({"processing": "mean"})
    assert r.status_code == 200 and r.json() == {"text": "RESULT"}
    assert sent[0]["system"].startswith("Rewrite the text as a cutting comeback.")
    assert sent[0]["user"] == "<text>\nhello lesley\n</text>" and sent[0]["temperature"] == 0.8
    assert logged and not any("ignored" in line for line in logged)


def test_processing_mean_is_a_plain_dictation_without_the_trigger(custom, monkeypatch):
    sent, logged = custom
    monkeypatch.setitem(wa.CONFIG, "custom_triggers", [dict(TICKET)])
    r = _post({"processing": "mean"})
    assert r.status_code == 200 and r.json() == {"text": "hello lesley"}
    assert sent == [] and len(logged) == 1 and "mean-mode" in logged[0]
    r = _post({"processing": "nonsense"})
    assert r.status_code == 400 and "mean" not in r.json()["error"]["message"]   # deprecated


def test_mean_mode_is_gone_from_the_server(tmp_path, monkeypatch):
    for name in ("_do_roast", "_mean_llm", "_mean_target", "_mean_system_prompt", "read_insults",
                 "sanitize_social_output", "ROAST_COMMAND_RE", "MEAN_BACKEND", "OLLAMA_ROAST_MODEL"):
        assert not hasattr(wa, name), name
    monkeypatch.setattr(wa, "TEMP_DIR", str(tmp_path))     # no config file: the built-in defaults
    cfg = wa.load_config()
    assert sorted(cfg) == ["name_corrections", "trigger_patterns", "vocabulary"]
    assert not os.path.exists(os.path.join(ROOT, "api", "mean_prompt.txt"))
    assert not os.path.exists(os.path.join(ROOT, "insults.md"))


@pytest.mark.parametrize("always,field,cleaned", [
    (True, None, True), (True, "off", False), (False, "on", True), (False, None, False)])
def test_phone_cleanup_switch_overrides_pc_default(monkeypatch, always, field, cleaned):
    monkeypatch.setattr(wa, "CLEANUP_ALWAYS", always)
    monkeypatch.setattr(wa, "_clean_dictation", lambda t, s: ("CLEANED", True))
    data = {"cleanup": field} if field else {}
    r = _post(data)
    assert (r.json()["text"] == "CLEANED") is cleaned
    assert client.get("/health").json()["cleanup_always"] is always


def test_bad_cleanup_value_is_an_error():
    assert _post({"cleanup": "maybe"}).status_code == 400


def test_ollama_requests_turn_thinking_off_and_retry_without_it(monkeypatch):
    calls = []

    class R:
        def __init__(self, code, text=""):
            self.status_code, self.text = code, text

        def raise_for_status(self):
            pass

        def json(self):
            return {"response": "ok"}

    def fake_post(url, json=None, timeout=None, **_):
        calls.append(json)
        # an older Ollama / model that rejects the field
        return R(400, '{"error":"think value is not supported"}') if "think" in json else R(200)
    monkeypatch.setattr(wa.requests, "post", fake_post)
    r = wa._ollama_generate("http://o/api/generate", {"model": "m", "prompt": "p"}, timeout=5)
    assert r.status_code == 200
    assert calls[0]["think"] is False and "think" not in calls[1]



def test_shortcuts_allow_commas_and_long_text_and_are_not_hints(vocab_file):
    addr = "here's my address: 123 Main St, Portland, OR 97201"
    r = client.post("/v1/name_corrections", json={"set": {"here's my address": addr}})
    assert r.status_code == 200
    assert "Lesley" in (wa.HOTWORDS or "")                 # a name: still a spelling hint
    assert "Portland" not in (wa.HOTWORDS or "")            # a shortcut: not a hint
    assert addr not in r.json()["from_name_corrections"]
    out = REAL_PROCESS("ok here's my address")
    assert out.endswith("Portland, OR 97201")


# --- /dictate/v1/edit_selection (voice-edit highlighted text) -------------------

SEL = "/dictate/v1/edit_selection"


def test_edit_selection_sends_highlight_and_spoken_instruction(monkeypatch):
    seen, logged = [], []
    monkeypatch.setattr(wa, "_call_edit_llm",
                        lambda system, user, fallback: (seen.append(user) or "EDITED", True))
    monkeypatch.setattr(wa, "_archive_audio", lambda *a, **k: logged.append("archive") or "")
    monkeypatch.setattr(wa, "_log_transcript", lambda *a, **k: logged.append("log"))
    r = _post({"selection": "see you tmrw"}, path=SEL)
    assert r.status_code == 200
    assert r.json() == {"text": "EDITED", "instruction": "hello lesley", "edited": True}
    assert "see you tmrw" in seen[0] and "hello lesley" in seen[0]   # raw: no corrections
    assert logged == []          # an instruction is never kept or logged


def test_edit_selection_gives_the_highlight_back_when_the_editor_fails(monkeypatch):
    monkeypatch.setattr(wa, "_call_edit_llm", lambda s, u, fallback, **kw: (fallback, False))
    r = _post({"selection": "keep me"}, path=SEL)
    assert r.json()["text"] == "keep me" and r.json()["edited"] is False


def test_edit_selection_needs_a_selection_and_audio():
    assert _post({}, path=SEL).json()["error"]["code"] == "missing_selection"
    assert _post({"selection": "x"}, path=SEL, with_file=False).status_code == 400
    r = _post({"selection": "x" * (wa.SELECTION_MAX_CHARS + 1)}, path=SEL)
    assert r.status_code == 413


# Cleanup sends worked examples as chat turns and runs at temperature 0.

def test_cleanup_sends_examples_and_temperature_zero(monkeypatch):
    seen = {}

    def fake(system, user, fallback, temperature=0.2, examples=None):
        seen.update(temperature=temperature, examples=examples, user=user)
        return "Cleaned.", True
    monkeypatch.setattr(wa, "_call_edit_llm", fake)
    out, ok = wa._clean_dictation("um cleaned", dict(wa.cleanup.DEFAULTS))
    assert (out, ok) == ("Cleaned.", True)
    assert seen["temperature"] == 0
    assert seen["examples"] == wa.cleanup.example_messages({})
    wa._clean_dictation("um cleaned", dict(wa.cleanup.DEFAULTS, shorten="strong"))
    assert seen["examples"] == []


def test_openai_edit_request_puts_examples_before_the_real_message(monkeypatch):
    sent = {}

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    def fake_post(url, json=None, headers=None, timeout=None, **_):
        sent.update(json)
        return R()
    monkeypatch.setattr(wa, "USE_OPENAI_EDIT", True)
    monkeypatch.setattr(wa.requests, "post", fake_post)
    ex = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    assert wa._call_edit_llm("SYS", "REAL", "fb", temperature=0.0, examples=ex) == ("ok", True)
    assert [m["content"] for m in sent["messages"]] == ["SYS", "a", "b", "REAL"]
    assert sent["temperature"] == 0.0
    wa._call_edit_llm("SYS", "REAL", "fb")
    assert [m["content"] for m in sent["messages"]] == ["SYS", "REAL"]


def test_ollama_edit_uses_chat_only_when_there_are_examples(monkeypatch):
    calls = []

    class R:
        status_code = 200
        text = ""

        def __init__(self, body):
            self.body = body

        def raise_for_status(self):
            pass

        def json(self):
            return self.body

    def fake_post(url, json=None, timeout=None, **_):
        calls.append((url, json))
        return R({"message": {"content": "from chat"}} if url.endswith("/api/chat") else {"response": "from generate"})
    monkeypatch.setattr(wa, "USE_OPENAI_EDIT", False)
    monkeypatch.setattr(wa, "OLLAMA_EDIT_API_URL", "http://o/api/generate")
    monkeypatch.setattr(wa.requests, "post", fake_post)
    ex = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    assert wa._call_edit_llm("SYS", "REAL", "fb", temperature=0.0, examples=ex) == ("from chat", True)
    url, body = calls[-1]
    assert url == "http://o/api/chat" and body["think"] is False
    assert [m["content"] for m in body["messages"]] == ["SYS", "a", "b", "REAL"]
    assert body["options"]["temperature"] == 0.0
    assert wa._call_edit_llm("SYS", "REAL", "fb") == ("from generate", True)
    assert calls[-1][0] == "http://o/api/generate" and calls[-1][1]["prompt"] == "REAL"


@pytest.mark.parametrize("openai", [True, False])
def test_an_ai_machine_that_is_off_is_given_up_on_quickly(monkeypatch, openai):
    """Its own short limit to connect; the long one is only for writing the answer."""
    seen = []

    def off(url, timeout=None, **_):
        seen.append(timeout)
        raise wa.requests.exceptions.ConnectTimeout("nobody home")
    monkeypatch.setattr(wa, "USE_OPENAI_EDIT", openai)
    monkeypatch.setattr(wa.requests, "post", off)
    assert wa._call_edit_llm("s", "u", fallback="my words") == ("my words", False)
    connect, answer = seen[0]
    assert connect <= 3 and answer >= 30

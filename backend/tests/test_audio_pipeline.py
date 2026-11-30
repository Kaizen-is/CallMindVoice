"""
The audio preprocessing pipeline (app/audio/): stages, honest status reporting, VAD, the isolation
provider plumbing, fallbacks, live-turn flags and the STT lab routes.

Voice isolation uses the real Nearfield model (models/nearfield/, skipped without onnxruntime) on
real recordings (benchmarks/stt-uz); the full measurements are in docs/audio-resource-requirements.md.
"""

import asyncio
import json
from collections.abc import Iterator

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.audio import isolation as iso
from app.audio import nearfield, store
from app.audio.dsp import conservative_gain, from_pcm16, highpass, level_db, peak_db, resample, to_wav, trim_edges
from app.audio.pipeline import ProcessingOptions, prepare_for_stt, prepare_live, run_pipeline
from app.audio.types import StageResult
from app.audio.vad import EnergyVad, SileroStream, SileroVad, VadSettings, set_silero_session
from app.auth import COOKIE, encode_session
from app.speech.wav import decode_wav, is_silent
from tests.conftest import SECRET
from tests.test_system import _seed_user

RATE = 16000


def voice(ms: float, rate: int = RATE, f0: float = 140.0, amp: float = 0.3) -> np.ndarray:
    """A crude voiced sound: harmonics of f0 with a syllable-rate envelope."""
    t = np.arange(int(rate * ms / 1000)) / rate
    x = sum(np.sin(2 * np.pi * f0 * k * t) / k for k in range(1, 12))
    env = 0.6 + 0.4 * np.sin(2 * np.pi * 4 * t)
    return (amp * x / 3 * env).astype(np.float32)


def silence(ms: float, rate: int = RATE, noise: float = 0.002) -> np.ndarray:
    rng = np.random.default_rng(int(ms))
    return (noise * rng.standard_normal(int(rate * ms / 1000))).astype(np.float32)


@pytest.fixture(autouse=True)
def _reset_audio(monkeypatch) -> Iterator[None]:  # noqa: ANN001
    for key in (
        "VOICE_ISOLATION_BROWSER", "VOICE_ISOLATION_PHONE", "VOICE_ISOLATION_FALLBACK", "SERVER_VAD",
        "SILERO_VAD_MODEL", "AUDIO_LAB", "NEARFIELD_MODEL", "NEARFIELD_QUALITY", "NEARFIELD_POST", "DEEPFILTER_BIN",
    ):  # fmt: skip
        monkeypatch.delenv(key, raising=False)
    # The real model is in the repo; tests that do not ask for it run without it.
    monkeypatch.setenv("SILERO_VAD_MODEL", "off")
    set_silero_session(None, "")
    store.clear()
    iso.reset()
    yield
    set_silero_session(None, "")
    store.clear()
    iso.reset()


# ── signal basics ───────────────────────────────────────────────────


def test_highpass_removes_hum_and_keeps_the_voice_band() -> None:
    t = np.arange(RATE) / RATE
    hum = np.sin(2 * np.pi * 30 * t).astype(np.float32)
    tone = np.sin(2 * np.pi * 1000 * t).astype(np.float32)
    assert level_db(highpass(hum, RATE)) < level_db(hum) - 30
    assert abs(level_db(highpass(tone, RATE)) - level_db(tone)) < 0.5


# ── VAD ─────────────────────────────────────────────────────────────


def test_energy_vad_finds_speech_with_preroll_and_keeps_short_pauses_inside() -> None:
    clip = np.concatenate([silence(600), voice(800), silence(250), voice(600), silence(900)])
    result = EnergyVad().detect(clip, RATE, VadSettings(min_silence_ms=700, pad_ms=250))
    assert len(result.segments) == 1  # the 250 ms hesitation does not split the turn
    seg = result.segments[0]
    assert 300 <= seg.start_ms <= 400  # 600 ms onset minus ~250 ms pre-roll
    assert seg.end_ms >= 2250  # the last syllable is kept, plus padding
    assert result.score_kind == "energy_score"


def test_a_single_spike_is_not_speech() -> None:
    clip = np.concatenate([silence(800), voice(60, amp=0.8), silence(800)])
    assert EnergyVad().detect(clip, RATE).segments == []


def test_quiet_speech_is_still_found() -> None:
    clip = np.concatenate([silence(500, noise=0.0005), voice(700, amp=0.01), silence(800, noise=0.0005)])
    assert len(EnergyVad().detect(clip, RATE).segments) == 1


class FakeSilero:
    """Stands in for the onnxruntime session: checks the tensors, answers from window energy."""

    def __init__(self) -> None:
        self.calls = 0

    def run(self, _outputs, feeds):  # noqa: ANN001, ANN201
        x, state, sr = feeds["input"], feeds["state"], feeds["sr"]
        assert x.dtype == np.float32 and state.shape == (2, 1, 128) and sr.dtype == np.int64
        assert x.shape == ((1, 576) if int(sr) == 16000 else (1, 288))
        self.calls += 1
        rms = float(np.sqrt(np.mean(x[:, -512 if int(sr) == 16000 else -256 :] ** 2)))
        return np.array([[min(1.0, rms * 20)]], dtype=np.float32), state + 1


def test_silero_runs_on_its_documented_tensors_and_segments() -> None:
    set_silero_session(FakeSilero())
    clip = np.concatenate([silence(600), voice(900), silence(1000)])
    result = SileroVad().detect(clip, RATE)
    assert result.engine == "silero" and result.score_kind == "probability"
    assert result.hop_ms == 32
    assert len(result.segments) == 1


def test_silero_state_is_per_stream() -> None:
    session = FakeSilero()
    a, b = SileroStream(session, 16000), SileroStream(session, 16000)
    a.prob(voice(32)[:512])
    assert float(a.state.sum()) != 0 and float(b.state.sum()) == 0
    a.reset()
    assert float(a.state.sum()) == 0


def test_silero_unavailable_is_reported_not_faked() -> None:
    result = asyncio.run(run_pipeline(voice(500), RATE, ProcessingOptions(vad="silero")))
    vad = result.stage("vad")
    assert vad and vad.status == "unavailable" and result.vad is None


# ── voice isolation (Nearfield, in process) ─────────────────────────


def _nearfield() -> None:
    pytest.importorskip("onnxruntime")
    if not nearfield.available(nearfield.DEFAULT_MODEL):
        pytest.skip("models/nearfield missing")


def test_isolation_off_is_reported_as_disabled() -> None:
    result = asyncio.run(run_pipeline(voice(500), RATE, ProcessingOptions()))
    assert result.stage("voice_isolation").status == "disabled"


def test_isolation_without_the_model_never_claims_to_have_run(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("NEARFIELD_MODEL", "off")
    x = voice(500)
    result = asyncio.run(run_pipeline(x, RATE, ProcessingOptions().for_profile("isolation")))
    stage = result.stage("voice_isolation")
    assert stage.status == "unavailable" and stage.error == "model_not_installed"
    assert np.allclose(result.samples, x, atol=1e-4)  # untouched


def test_isolation_runs_at_16k_and_says_so() -> None:
    _nearfield()
    x = voice(1200, rate=48000)
    opts = ProcessingOptions(vad="off").for_profile("isolation")
    result = asyncio.run(run_pipeline(x, 48000, opts))
    stage = result.stage("voice_isolation")
    assert stage.status == "ran" and stage.provider == "nearfield" and stage.ms > 0
    assert stage.sample_rate_in == 48000 and stage.sample_rate_out == 16000  # not passed off as 48 kHz
    assert result.listen_rate == 16000 and result.sample_rate == 16000
    assert result.stage("resample").status == "bypassed"  # already at the STT rate
    assert len(result.samples) == pytest.approx(len(x) / 3, abs=2)  # same length, time-aligned


def test_a_failing_isolator_falls_back_to_the_original(monkeypatch) -> None:  # noqa: ANN001
    _nearfield()

    def boom(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("boom")

    monkeypatch.setattr(nearfield, "clean", boom)
    x = voice(500)
    result = asyncio.run(run_pipeline(x, RATE, ProcessingOptions().for_profile("isolation")))
    stage = result.stage("voice_isolation")
    assert stage.status == "failed" and "boom" in stage.error
    assert np.allclose(result.samples, x, atol=1e-4)


def _room(x: np.ndarray, seed: int = 1) -> np.ndarray:
    """A talker ~2-3 m away: direct sound plus a 0.5 s diffuse tail (direct-to-reverberant -3 dB)."""
    rng = np.random.default_rng(seed)
    n = int(RATE * 0.6)
    t = np.arange(n) / RATE
    tail = rng.standard_normal(n) * np.exp(-6.9 * t / 0.5)
    tail[: int(0.004 * RATE)] = 0
    tail *= 10 ** (3 / 20) / np.sqrt(np.sum(tail**2))
    tail[0] = 1.0
    return np.convolve(x, tail)[: len(x)].astype(np.float32)


def _at(x: np.ndarray, rms: float) -> np.ndarray:
    return (x / max(1e-9, float(np.sqrt(np.mean(x**2)))) * rms).astype(np.float32)


def test_real_nearfield_turns_down_a_colleague_across_the_room() -> None:
    _nearfield()
    caller = _at(_person("03"), 0.06)
    other = _at(_room(np.resize(_person("08"), len(caller))), 0.06)  # as loud as the caller

    def residual_db(y: np.ndarray) -> float:
        """What is left that is NOT the caller, relative to the caller (projection on the clean voice)."""
        a = float(np.dot(y, caller) / np.dot(caller, caller))
        return level_db(y - a * caller) - level_db(a * caller)

    out = iso.isolate_sync(caller + other, RATE, nearfield.DEFAULT_MODEL, "none")[0]
    assert residual_db(out) < residual_db(caller + other) - 6


def test_a_call_remembers_its_caller_for_later_turns() -> None:
    _nearfield()
    caller = _at(_person("05"), 0.06)
    colleague = _at(_room(_person("09")), 0.03)
    first = iso.isolate_sync(caller, RATE, nearfield.DEFAULT_MODEL, "none", call_id="c1")[1]
    assert first.status == "ran" and "first turn" in " ".join(first.notes) and iso.primed("c1")
    fresh = iso.isolate_sync(colleague, RATE, nearfield.DEFAULT_MODEL, "none")[0]
    later, stage = iso.isolate_sync(colleague, RATE, nearfield.DEFAULT_MODEL, "none", call_id="c1")
    assert "continued" in " ".join(stage.notes)
    # A new stream keeps a lone background voice (the nearest so far); the primed call turns it down.
    assert level_db(later) < level_db(fresh) - 6
    again = iso.isolate_sync(colleague, RATE, nearfield.DEFAULT_MODEL, "none", call_id="c1")[0]
    assert np.array_equal(again, later)  # same clip, same answer (the prefetch and the turn agree)
    iso.forget("c1")
    assert not iso.primed("c1")


def test_short_background_words_are_nothing_heard_but_the_callers_are_kept(monkeypatch) -> None:  # noqa: ANN001
    # Nobody talks to the agent; a colleague across the room says "yaxshi". Isolation turns it down
    # but not to nothing; far below the caller's own voice in the call, it reaches STT as silence.
    _nearfield()
    monkeypatch.setenv("VOICE_ISOLATION_BROWSER", "1")
    pad = silence(300)
    caller = _at(_person("03"), 0.06)
    colleague = _at(_room(_person("08")), 0.06)
    asyncio.run(prepare_for_stt(to_wav(np.concatenate([pad, caller, pad]), RATE), "browser", "c2"))
    word = colleague[int(RATE * 1.5) : int(RATE * 2.2)]
    out, _ = decode_wav(asyncio.run(prepare_for_stt(to_wav(np.concatenate([pad, word, pad]), RATE), "browser", "c2")))
    assert len(out) == 0
    report = iso.last_turn("c2")
    assert report["background"] and report["belowCallerDb"] >= 15
    # The caller's own short word, a little softer than before, is kept.
    own = caller[int(RATE * 1.5) : int(RATE * 2.2)] * 0.5
    out, _ = decode_wav(asyncio.run(prepare_for_stt(to_wav(np.concatenate([pad, own, pad]), RATE), "browser", "c2")))
    assert len(out) > 0 and not iso.last_turn("c2")["background"]
    monkeypatch.setenv("VOICE_ISOLATION_BACKGROUND_DB", "off")
    out, _ = decode_wav(asyncio.run(prepare_for_stt(to_wav(np.concatenate([pad, word, pad]), RATE), "browser", "c2")))
    assert len(out) > 0  # switched off: as before
    iso.forget("c2")


# ── profiles and the quality fixes ──────────────────────────────────


def test_the_clip_resampler_keeps_the_speech_band_and_folds_nothing_back() -> None:
    t = np.arange(48000) / 48000
    for hz, lo, hi in ((1000, -0.1, 0.1), (6000, -0.1, 0.1), (7300, -0.3, 0.1)):
        tone = np.sin(2 * np.pi * hz * t).astype(np.float32)
        y = resample(tone, 48000, 16000)
        assert lo < level_db(y[800:-800]) - level_db(tone) < hi, hz
    alias = resample(np.sin(2 * np.pi * 10000 * t).astype(np.float32), 48000, 16000)
    assert level_db(alias[800:-800]) < -80  # 10 kHz must not come back as 6 kHz


def test_gain_only_lifts_clearly_quiet_clips() -> None:
    loud = voice(500, amp=1.0)  # peak about -5 dBFS
    assert conservative_gain(loud)[1] == 1.0  # loud enough: never touched, never turned down
    quiet = voice(500, amp=0.01)
    out, gain = conservative_gain(quiet)
    assert gain == pytest.approx(10 ** (12 / 20))  # at most +12 dB
    assert peak_db(out) <= -3.0 + 1e-6


def test_trim_keeps_the_pauses_inside_the_speech() -> None:
    clip = np.concatenate([silence(1000), voice(700), silence(900), voice(700), silence(1000)])
    segs = EnergyVad().detect(clip, RATE, VadSettings(min_silence_ms=300, pad_ms=150)).segments
    assert len(segs) == 2
    out = trim_edges(clip, RATE, segs)
    assert len(out) / RATE == pytest.approx((segs[-1].end_ms - segs[0].start_ms) / 1000, abs=0.002)
    assert len(out) / RATE > 2.2  # the 0.9 s pause is still there


def test_original_profile_is_a_true_bypass_and_minimal_only_converts() -> None:
    x = (voice(800, rate=48000) * 0.2).astype(np.float32)
    orig = asyncio.run(run_pipeline(x, 48000, ProcessingOptions(vad="off").for_profile("original")))
    assert orig.sample_rate == 48000 and np.array_equal(orig.samples, x)
    assert not [s.name for s in orig.stages if s.status == "ran"]
    mini = asyncio.run(run_pipeline(x, 48000, ProcessingOptions(vad="off").for_profile("minimal")))
    assert mini.listen_rate == 48000 and np.array_equal(mini.listen, x)  # listening copy untouched
    assert mini.sample_rate == 16000 and [s.name for s in mini.stages if s.status == "ran"] == ["resample"]
    d = ProcessingOptions()  # defaults: no high-pass, no gain, no trim
    assert (d.highpass, d.gain, d.trim) == (False, False, False)


def test_enhancement_without_the_binary_is_unavailable() -> None:
    result = asyncio.run(run_pipeline(voice(500), RATE, ProcessingOptions(vad="off").for_profile("enhance")))
    assert result.stage("enhancement").status == "unavailable"


# ── live turns ──────────────────────────────────────────────────────


def test_live_turns_are_untouched_by_default() -> None:
    wav = to_wav(voice(700), RATE)
    assert asyncio.run(prepare_for_stt(wav, "phone")) is wav
    assert asyncio.run(prepare_live(wav, "browser")) is wav


def test_reject_fallback_turns_untrusted_audio_into_nothing_heard(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("VOICE_ISOLATION_PHONE", "1")
    monkeypatch.setenv("VOICE_ISOLATION_FALLBACK", "reject")
    monkeypatch.setenv("NEARFIELD_MODEL", "off")  # the model cannot run
    out = asyncio.run(prepare_live(to_wav(voice(700, rate=8000), 8000), "phone"))
    assert is_silent(out)
    # The browser route has its own flag: still untouched.
    wav = to_wav(voice(700), RATE)
    assert asyncio.run(prepare_live(wav, "browser")) is wav


def test_server_vad_trims_a_live_turn_to_speech(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("SERVER_VAD", "energy")
    wav = to_wav(np.concatenate([silence(1500), voice(700), silence(1500)]), RATE)
    out, rate = decode_wav(asyncio.run(prepare_for_stt(wav, "browser")))
    assert rate == RATE and 0.9 < len(out) / RATE < 1.6  # ~0.7 s speech + padding, not 3.7 s


def test_background_only_audio_becomes_nothing_heard_with_server_vad(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("SERVER_VAD", "energy")
    assert is_silent(asyncio.run(prepare_for_stt(to_wav(silence(2000), RATE), "phone")))


def test_sessions_run_concurrently_without_mixing() -> None:
    clips = [voice(400 + 100 * i, f0=110 + 20 * i) for i in range(6)]

    async def all_at_once() -> list:
        return await asyncio.gather(*(run_pipeline(c, RATE, ProcessingOptions(vad="off")) for c in clips))

    results = asyncio.run(all_at_once())
    for clip, result in zip(clips, results, strict=True):
        assert np.allclose(result.samples, clip, atol=1e-4)


# ── the STT lab routes ──────────────────────────────────────────────


@pytest.fixture
def api(data_dir, sql) -> Iterator[TestClient]:  # noqa: ANN001
    from app.main import create_app

    sid = _seed_user(sql)
    with TestClient(create_app()) as client:
        client.cookies.set(COOKIE, encode_session(sid, SECRET))
        yield client


def test_the_lab_needs_a_login(data_dir) -> None:  # noqa: ANN001
    from app.main import create_app

    with TestClient(create_app()) as anon:
        assert anon.get("/audio/capabilities").status_code == 401
        assert anon.post("/audio/process", files={"file": ("a.wav", b"x")}).status_code == 401


def test_capabilities_say_what_is_really_available(api, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("NEARFIELD_MODEL", "off")
    caps = api.get("/audio/capabilities").json()
    assert caps["noiseSuppression"]["available"] is False
    assert caps["profiles"] == ["original", "minimal", "isolation", "enhance", "combined"]
    assert caps["voiceIsolation"]["id"] == "nearfield" and caps["voiceIsolation"]["available"] is False
    assert caps["enhancement"]["available"] is False  # DEEPFILTER_BIN not set
    assert {v["id"]: v["available"] for v in caps["vad"]} == {"energy": True, "silero": False}


def test_process_returns_every_version_with_honest_facts(api, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("NEARFIELD_MODEL", "off")
    clip = np.concatenate([silence(500, rate=48000), voice(900, rate=48000), silence(700, rate=48000)])
    options = {"profile": "minimal", "highpass": True, "vad": "energy", "trim": True}
    res = api.post(
        "/audio/process", files={"file": ("rec.wav", to_wav(clip, 48000))}, data={"options": json.dumps(options)}
    )
    assert res.status_code == 200
    body = res.json()
    stages = {s["name"]: s for s in body["stages"]}
    assert stages["highpass"]["status"] == "ran" and stages["gain"]["status"] == "disabled"
    assert stages["voice_isolation"]["status"] == "disabled" and stages["trim"]["status"] == "ran"
    assert body["metrics"]["inputSampleRate"] == 48000 and body["metrics"]["outputSampleRate"] == 16000
    assert len(body["vad"]["segments"]) == 1
    assert set(body["clips"]) == {"raw", "highpass", "final"}
    v = body["versions"]
    assert v["original"]["status"] == "ok" and v["original"]["changed"] is False
    assert v["original"]["listen"]["token"] == body["original"]["token"]  # the original itself, not a copy
    assert v["original"]["stt"]["sampleRate"] == 48000  # bypass: nothing converted
    assert v["minimal"]["listen"]["sampleRate"] == 48000 and v["minimal"]["stt"]["sampleRate"] == 16000
    assert v["isolation"] == {"profile": "isolation", "status": "unavailable", "error": "isolation_not_installed"}
    assert v["enhance"]["status"] == "unavailable" and v["combined"]["status"] == "unavailable"
    for key in ("peakDb", "rmsDb", "clipped", "durationMs"):
        assert key in v["minimal"]["listen"]
    raw = api.get(f"/audio/clip/{body['clips']['raw']['token']}")
    assert raw.status_code == 200 and raw.headers["content-type"] == "audio/wav"
    final, rate = decode_wav(api.get(f"/audio/clip/{body['clips']['final']['token']}").content)
    assert rate == 16000 and len(final) / rate == pytest.approx(body["metrics"]["outputDurationMs"] / 1000, abs=0.01)


def test_a_profile_that_cannot_run_is_refused_not_substituted(api, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("NEARFIELD_MODEL", "off")
    res = api.post(
        "/audio/process",
        files={"file": ("rec.wav", to_wav(voice(600), RATE))},
        data={"options": json.dumps({"profile": "isolation"})},
    )
    assert res.status_code == 409 and res.json()["error"] == "isolation_not_installed"


def test_clips_belong_to_their_owner(api) -> None:  # noqa: ANN001
    token = store.put("someone:else", b"RIFF")
    assert api.get(f"/audio/clip/{token}").status_code == 404
    assert api.get("/audio/clip/nope").status_code == 404


def test_process_rejects_what_it_cannot_read(api, monkeypatch) -> None:  # noqa: ANN001
    assert api.post("/audio/process", files={"file": ("a.mp3", b"ID3....")}).status_code == 415
    assert api.post("/audio/process", data={"options": "{}"}).status_code == 400
    monkeypatch.setenv("AUDIO_LAB", "0")
    assert api.post("/audio/process", files={"file": ("a.wav", to_wav(voice(300), RATE))}).status_code == 404


def test_pcm_helpers_round_trip() -> None:
    x = voice(100)
    back, rate = decode_wav(to_wav(x, RATE))
    assert rate == RATE and np.allclose(back, x, atol=1e-4)
    assert len(from_pcm16(b"\x00\x00\xff\x7f")) == 2


# ── the real Silero model on a real recording (skipped without onnxruntime) ──


def _real_silero(monkeypatch) -> SileroVad:  # noqa: ANN001
    pytest.importorskip("onnxruntime")
    from app.config import REPO_ROOT

    model = REPO_ROOT / "models" / "silero-vad" / "silero_vad.onnx"
    if not model.is_file():
        pytest.skip("models/silero-vad/silero_vad.onnx missing")
    monkeypatch.setenv("SILERO_VAD_MODEL", str(model))
    set_silero_session(None, "")
    return SileroVad()


def _person(n: str) -> np.ndarray:
    from app.config import REPO_ROOT

    samples, rate = decode_wav((REPO_ROOT / "benchmarks" / "stt-uz" / f"{n}.wav").read_bytes())
    assert rate == RATE
    return samples


def _clicks(n: int) -> np.ndarray:
    rng = np.random.default_rng(3)
    out = np.zeros(n, np.float32)
    for at in range(4800, n - 200, 2880):  # a key every 180 ms
        out[at : at + 80] += 0.5 * rng.standard_normal(80) * np.exp(-np.arange(80) / 12)
    return out


def test_real_silero_finds_a_real_speaker_and_ignores_keyboard_clicks(monkeypatch) -> None:  # noqa: ANN001
    silero = _real_silero(monkeypatch)
    pad = np.zeros(RATE, np.float32)
    speech = np.concatenate([pad, _person("01"), pad])
    clicks = _clicks(len(speech))
    found = silero.detect(speech + clicks, RATE).segments
    assert found and found[0].start_ms >= 900 and found[-1].end_ms <= len(speech) / RATE * 1000
    assert silero.detect(clicks, RATE).segments == []  # typing is not speech
    # The energy VAD, for contrast, takes the typing for speech.
    assert EnergyVad().detect(clicks, RATE).segments


def test_real_silero_runs_far_faster_than_real_time(monkeypatch) -> None:  # noqa: ANN001
    import time

    silero = _real_silero(monkeypatch)
    audio = np.tile(_person("02"), 4)
    started = time.perf_counter()
    silero.detect(audio, RATE)
    assert time.perf_counter() - started < 0.2 * len(audio) / RATE


def test_profiles_of_one_request_share_each_model_stage(monkeypatch) -> None:  # noqa: ANN001
    calls = []

    async def fake_isolate(x, rate, model, post, call_id=None):  # noqa: ANN001, ANN202
        calls.append(len(x))
        await asyncio.sleep(0.01)
        return x * 0.5, StageResult("voice_isolation", "ran", 1.0, provider="nearfield", sample_rate_out=rate)

    monkeypatch.setattr(iso, "isolate", fake_isolate)
    x = voice(600)
    shared: dict = {}

    async def both() -> list:
        opts = ProcessingOptions(vad="off")
        return await asyncio.gather(
            run_pipeline(x, RATE, opts.for_profile("isolation"), shared=shared),
            run_pipeline(x, RATE, opts.for_profile("combined"), shared=shared),
        )

    a, b = asyncio.run(both())
    assert len(calls) == 1  # computed once, used by both
    assert np.allclose(a.listen, x * 0.5) and b.stage("voice_isolation").status == "ran"


def _call_file() -> np.ndarray:
    """The caller, a colleague across the room, the caller again, a short colleague word."""
    caller = _at(_person("03"), 0.06)
    colleague = _at(_room(_person("08")), 0.06)
    gap = np.zeros(int(RATE * 1.6), np.float32)
    parts = [gap[: RATE // 2], caller, gap, colleague[: RATE * 3], gap, caller[RATE * 2 : RATE * 5], gap]
    parts += [colleague[RATE * 4 : int(RATE * 4.7)], gap]
    return np.concatenate(parts).astype(np.float32)


def test_a_call_simulated_over_a_file_checks_each_phrase_as_a_call_would() -> None:
    _nearfield()
    from app.audio import simulation

    x = _call_file()
    sim = simulation.simulate(x, RATE)
    outcomes = [p.outcome for p in sim.phrases]
    assert outcomes[0] == "first" and outcomes[2] == "caller", outcomes
    # The room, ignored: by voice where the voiceprint can judge it, by isolation's level where not.
    assert outcomes[1] in ("background", "not_caller") and outcomes[3] in ("background", "not_caller"), outcomes
    assert sim.phrases[1].acceptance["action"] == "drop" and sim.phrases[3].acceptance["action"] == "drop"
    assert sim.phrases[2].isolation["belowCallerDb"] < 6 and sim.phrases[1].isolation["belowCallerDb"] >= 15
    assert len(sim.heard) == len(x)
    colleague = sim.phrases[1]
    a = int(colleague.start_ms * RATE / 1000)
    assert not np.any(sim.heard[a : a + len(colleague.raw)])  # nothing of it reaches STT
    assert np.any(sim.heard[: int(sim.phrases[0].end_ms * RATE / 1000)])  # the caller does
    # A first phrase chosen by hand: the colleague. The checks then protect them, as a real call would.
    first = (sim.phrases[1].start_ms, sim.phrases[1].end_ms)
    wrong = simulation.simulate(x, RATE, caller=first)
    assert wrong.phrases[0].start_ms == first[0] and wrong.phrases[0].outcome == "first"


def test_the_simulate_endpoint(api) -> None:  # noqa: ANN001
    _nearfield()
    x = _call_file()
    res = api.post("/audio/simulate", files={"file": ("rec.wav", to_wav(x, RATE))}, data={"options": "{}"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["isolation"]["used"] and body["backgroundDb"] == 15.0
    assert [p["outcome"] for p in body["phrases"]][:2] == ["first", "background"]
    heard, rate = decode_wav(api.get(f"/audio/clip/{body['heard']['token']}").content)
    assert rate == 16000 and abs(len(heard) - len(x)) <= 1
    assert api.get(f"/audio/clip/{body['phrases'][0]['raw']}").status_code == 200
    opts = json.dumps({"callerFromMs": 8000, "callerToMs": 11500})
    picked = api.post("/audio/simulate", files={"file": ("rec.wav", to_wav(x, RATE))}, data={"options": opts}).json()
    assert picked["phrases"][0]["startMs"] == 8000
    bad = api.post(
        "/audio/simulate",
        files={"file": ("rec.wav", to_wav(x, RATE))},
        data={"options": '{"callerFromMs": "x", "callerToMs": 2}'},
    )
    assert bad.status_code == 400

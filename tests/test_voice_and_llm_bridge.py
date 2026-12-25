"""Regression tests for 13_agents parity, 15_voice TTS adapter, and live-LLM bridge."""

from __future__ import annotations

import base64
import io
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from veil_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
_API_DIR = ROOT / "04_runtime" / "game_api"
if str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))

from engine import Talk, VeilGameEngine
from server import create_app

LLM_MOD = load_module("llm_provider", ROOT / "04_runtime" / "llm_provider.py")
QUARANTINE_MOD = load_module("quarantine", ROOT / "05_alignment" / "quarantine.py")
VOICE_PROV = load_module("voice_provider", ROOT / "04_runtime" / "voice_provider.py")
IMAGE_PROV = load_module("image_provider", ROOT / "04_runtime" / "image_provider.py")
INTENT_MOD = load_module("intent_classifier", ROOT / "04_runtime" / "intent_classifier.py")
TTS_MOD = load_module("veil_tts_adapter", ROOT / "15_voice" / "tts_adapter.py")


def test_all_15_agents_load_prompt_profile_and_relationships() -> None:
    roster = json.loads((ROOT / "13_agents" / "roster_index.json").read_text(encoding="utf-8"))[
        "characters"
    ]
    assert len(roster) == 15

    for char in roster:
        cid = char["id"]
        assert LLM_MOD.find_agent_dir(cid) is not None
        assert LLM_MOD.load_system_prompt(cid).strip(), f"Empty system_prompt.md for {cid}"
        assert LLM_MOD.load_profile(cid), f"Empty profile.json for {cid}"
        assert LLM_MOD.load_relationships(cid), f"Empty relationships.json for {cid}"
        req = VOICE_PROV.build_tts_request(cid, "Listen to the Prism.")
        assert req["voice_id"]
        assert req["delivery"]


def test_tts_adapter_offline_wav_and_live_http(tmp_path: Path, monkeypatch) -> None:
    queue_file = tmp_path / "tts_queue.jsonl"
    adapter = TTS_MOD.VeilTTSAdapter(queue_path=queue_file)

    offline = adapter.synthesize("mira", "The lanterns remember.", veil_state="quasar_active")
    assert offline["ok"] is True
    assert offline["mode"] == "synthetic_wav"
    assert offline["emotion"] == "intimate_grave"
    assert offline["audio_base64"].startswith("data:audio/wav;base64,")
    raw_wav = base64.b64decode(offline["audio_base64"].split(",", 1)[1])
    assert raw_wav[:4] == b"RIFF"
    assert raw_wav[8:12] == b"WAVE"
    assert queue_file.is_file()
    assert len(queue_file.read_text(encoding="utf-8").splitlines()) == 1

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps({"audio_url": "http://127.0.0.1:9911/out/mira.wav"}).encode("utf-8")

    monkeypatch.setenv("VEIL_TTS_URL", "http://127.0.0.1:9911")
    monkeypatch.setattr(TTS_MOD.urllib.request, "urlopen", lambda *a, **kw: _FakeResp())

    live = adapter.synthesize("solenne", "Warmth is a doorway.", queue=False)
    assert live["mode"] == "live"
    assert live["audio_url"] == "http://127.0.0.1:9911/out/mira.wav"

    # XTTS serve.py returns local WAV file path + sample_rate; adapter should inline as base64
    local_wav = tmp_path / "veil_mira.wav"
    local_wav.write_bytes(TTS_MOD.render_harmonic_wav(220.0))

    class _FakeXTTSResp:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _fake_urlopen(req, timeout=0):
        if req.full_url.endswith("/health"):
            return _FakeXTTSResp({"loaded": True, "device": "cuda", "model": "xtts_v2"})
        if req.full_url.endswith("/unload"):
            return _FakeXTTSResp({"loaded": False})
        return _FakeXTTSResp({"path": str(local_wav), "sample_rate": 24000})

    monkeypatch.setattr(TTS_MOD.urllib.request, "urlopen", _fake_urlopen)
    local_live = adapter.synthesize("mira", "Hear the lanterns.", queue=False)
    assert local_live["mode"] == "live"
    assert local_live["audio_base64"].startswith("data:audio/wav;base64,")
    health = adapter.check_health()
    assert health["ok"] is True and health["health"]["loaded"] is True
    unload = adapter.unload()
    assert unload["ok"] is True and unload["result"]["loaded"] is False

    profiles = adapter.list_profiles()
    assert len(profiles) == 15
    for cid, prof in profiles.items():
        assert prof.get("xtts_speaker"), f"{cid} missing xtts_speaker"
        assert prof.get("qwen_speaker"), f"{cid} missing qwen_speaker"


def test_live_llm_talk_bridge_with_alignment_gate(monkeypatch) -> None:
    engine = VeilGameEngine(repo_root=ROOT, db_path=":memory:")
    try:
        monkeypatch.setenv("VEIL_USE_LIVE_LLM", "1")
        monkeypatch.setattr(
            LLM_MOD,
            "generate_agent_output",
            lambda agent_id, user_prompt=None: {
                "output": "Live Prism cadence from Mira beneath the lanterns.",
                "model": "qwen3:8b",
                "fallback": False,
            },
        )
        res = engine.play(
            Talk("mira", "Why do these Caetherra lanterns burn so brightly when dusk falls?")
        )
        assert res.ok is True
        assert res.reply is not None
        assert res.reply.text == "Live Prism cadence from Mira beneath the lanterns."

        # If alignment quarantines the candidate, engine must fall back cleanly to offline beats
        monkeypatch.setattr(
            QUARANTINE_MOD,
            "should_quarantine",
            lambda score_dict, veil_state="calm": (True, "blocked_by_test"),
        )
        res_fallback = engine.play(
            Talk("mira", "I wonder what lies past the surface warmth here?")
        )
        assert res_fallback.ok is True
        assert res_fallback.reply is not None
        assert res_fallback.reply.text != "Live Prism cadence from Mira beneath the lanterns."
    finally:
        engine.close()


def test_voice_and_llm_fastapi_endpoints() -> None:
    app = create_app(db_path=":memory:")
    client = TestClient(app)

    profiles = client.get("/api/voice/profiles")
    assert profiles.status_code == 200
    assert "mira" in profiles.json()["voices"]
    assert profiles.json()["voices"]["mira"]["xtts_speaker"] == "Ana Florence"
    assert "kaelen_lanternwright" in profiles.json()["voices"]

    v_health = client.get("/api/voice/health")
    assert v_health.status_code == 200
    assert "configured" in v_health.json()

    v_unload = client.post("/api/voice/unload")
    assert v_unload.status_code == 200
    assert "ok" in v_unload.json()

    synth = client.post(
        "/api/voice/synthesize",
        json={"npc_id": "mira", "text": "Step closer to the threshold.", "queue": False},
    )
    assert synth.status_code == 200
    body = synth.json()
    assert body["ok"] is True
    assert body["mode"] == "synthetic_wav"
    assert io.BytesIO(base64.b64decode(body["audio_base64"].split(",", 1)[1])).read(4) == b"RIFF"

    bad_synth = client.post("/api/voice/synthesize", json={"npc_id": "nonexistent", "text": "hi"})
    assert bad_synth.status_code == 404

    llm_stat = client.get("/api/llm/status")
    assert llm_stat.status_code == 200
    assert len(llm_stat.json()["agents_with_prompts"]) == 15
    assert "openai_base_url" in llm_stat.json()

    preview = client.post(
        "/api/dialogue/llm-preview",
        json={"npc_id": "mira", "message": "Why do the lanterns dim?", "execute_live": False},
    )
    assert preview.status_code == 200
    p_body = preview.json()
    assert p_body["ok"] is True
    assert p_body["system_prompt_loaded"] is True
    assert "Why do the lanterns dim?" in p_body["user_prompt"]

    bad_preview = client.post(
        "/api/dialogue/llm-preview",
        json={"npc_id": "missing_npc", "message": "hello"},
    )
    assert bad_preview.status_code == 404


def test_llm_provider_openai_backend(monkeypatch) -> None:
    monkeypatch.setenv("VEIL_LLM_BACKEND", "openai")
    monkeypatch.setenv("VEIL_OPENAI_BASE_URL", "http://127.0.0.1:1234")
    monkeypatch.delenv("VEIL_LLM_MODEL", raising=False)

    class _FakeOpenAIResp:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _fake_open(req, timeout=0):
        if req.full_url.endswith("/v1/models"):
            return _FakeOpenAIResp({"data": [{"id": "gemma-4-12b-qat"}]})
        return _FakeOpenAIResp(
            {"choices": [{"message": {"content": "The Prism remembers calm voices."}}]}
        )

    monkeypatch.setattr(LLM_MOD.urllib.request, "urlopen", _fake_open)
    out = LLM_MOD.generate_agent_output("mira", "Tell me about the lanterns.")
    assert out["fallback"] is False
    assert out["backend"] == "openai"
    assert out["model"] == "gemma-4-12b-qat"
    assert "Prism" in out["output"]


def test_chromatic_router_defers_xtts_and_llm_when_comfy_busy(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VEIL_ROUTER_URL", "http://127.0.0.1:8795")
    monkeypatch.setenv("VEIL_TTS_URL", "http://127.0.0.1:8793")
    monkeypatch.setenv("VEIL_LLM_BACKEND", "openai")

    called_urls: list[str] = []

    class _FakeRouterResp:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _fake_open(req, timeout=0):
        called_urls.append(req.full_url)
        if req.full_url.endswith("/status"):
            return _FakeRouterResp(
                {
                    "holder": "comfy",
                    "released": False,
                    "comfy": [{"name": "art", "state": "busy", "running": 1, "pending": 18}],
                }
            )
        if req.full_url.endswith("/unload"):
            return _FakeRouterResp({"loaded": False})
        raise AssertionError(f"Unexpected GPU call while ComfyUI busy: {req.full_url}")

    monkeypatch.setattr(TTS_MOD.urllib.request, "urlopen", _fake_open)
    monkeypatch.setattr(LLM_MOD.urllib.request, "urlopen", _fake_open)

    adapter = TTS_MOD.VeilTTSAdapter(queue_path=tmp_path / "q.jsonl")
    voice_out = adapter.synthesize("mira", "Hello", queue=False)
    assert voice_out["mode"] == "synthetic_wav"
    assert voice_out["deferred_by_router"] is True
    assert voice_out["router_holder"] == "comfy"
    assert any(u.endswith("/unload") for u in called_urls)
    assert not any(u.endswith("/speak") for u in called_urls)

    llm_out = LLM_MOD.generate_agent_output("mira", "Hello")
    assert llm_out["fallback"] is True
    assert llm_out["deferred_by_router"] is True
    assert llm_out["router_holder"] == "comfy"
    assert not any("/v1/chat/completions" in u for u in called_urls)

    app = create_app(db_path=":memory:")
    client = TestClient(app)
    r_stat = client.get("/api/router/status")
    assert r_stat.status_code == 200
    assert "configured" in r_stat.json()


@pytest.mark.parametrize("status_payload", [None, [], {}, {"holder": []}, {"holder": "unknown"}])
def test_configured_router_with_unverified_gpu_holder_defers_both_backends(
    tmp_path: Path, monkeypatch, status_payload,
) -> None:
    monkeypatch.setenv("VEIL_ROUTER_URL", "http://127.0.0.1:8795")
    monkeypatch.setenv("VEIL_TTS_URL", "http://127.0.0.1:8793")
    monkeypatch.setenv("VEIL_LLM_BACKEND", "openai")

    class StatusResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(status_payload).encode("utf-8")

    def fake_open(req, **kwargs):
        assert req.full_url == "http://127.0.0.1:8795/status"
        if status_payload is None:
            raise TimeoutError("Router status timed out")
        return StatusResponse()

    monkeypatch.setattr(TTS_MOD.urllib.request, "urlopen", fake_open)
    adapter = TTS_MOD.VeilTTSAdapter(queue_path=tmp_path / "tts_queue.jsonl")
    voice = adapter.synthesize("mira", "Hello", queue=False)
    llm = LLM_MOD.generate_agent_output("mira", "Hello")

    assert voice["mode"] == "synthetic_wav"
    assert voice["deferred_by_router"] is True
    assert voice["router_holder"] == "unknown"
    assert llm["fallback"] is True
    assert llm["deferred_by_router"] is True
    assert llm["router_holder"] == "unknown"


def _router_status_opener(holder: str, comfy_state: str = "idle"):
    class StatusResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            busy = comfy_state == "busy"
            return json.dumps(
                {
                    "holder": holder,
                    "released": holder == "idle",
                    "comfy": [
                        {
                            "name": "art",
                            "state": comfy_state,
                            "running": 1 if busy else 0,
                            "pending": 0,
                        }
                    ],
                }
            ).encode("utf-8")

    def fake_open(req, **kwargs):
        url = str(req.full_url)
        if url.endswith("/status"):
            return StatusResponse()
        if url.endswith("/unload"):
            class UnloadResponse:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self) -> bytes:
                    return json.dumps({"loaded": False}).encode("utf-8")

            return UnloadResponse()
        raise AssertionError(f"Unexpected GPU call while holder={holder}: {req.full_url}")

    return fake_open


@pytest.mark.parametrize("holder", ["training", "lmstudio", "ollama", "mixed"])
def test_router_defers_live_calls_on_non_idle_or_cross_holder(
    tmp_path: Path, monkeypatch, holder: str
) -> None:
    monkeypatch.setenv("VEIL_ROUTER_URL", "http://127.0.0.1:8795")
    monkeypatch.setenv("VEIL_TTS_URL", "http://127.0.0.1:8793")
    monkeypatch.setenv("VEIL_LLM_BACKEND", "openai")
    fake_open = _router_status_opener(holder)
    monkeypatch.setattr(TTS_MOD.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(LLM_MOD.urllib.request, "urlopen", fake_open)

    adapter = TTS_MOD.VeilTTSAdapter(queue_path=tmp_path / "tts_queue.jsonl")
    voice = adapter.synthesize("mira", "Hello", queue=False)

    assert voice["mode"] == "synthetic_wav"
    assert voice["deferred_by_router"] is True
    assert voice["router_holder"] == holder
    if holder == "lmstudio":
        class _OpenAIResp:
            def __init__(self, payload: dict) -> None:
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return json.dumps(self._payload).encode("utf-8")

        def openai_open(req, **kwargs):
            url = str(req.full_url)
            if url.endswith("/status"):
                return fake_open(req, **kwargs)
            if url.endswith("/v1/models"):
                return _OpenAIResp({"data": [{"id": "local-model"}]})
            return _OpenAIResp(
                {"choices": [{"message": {"content": "The Prism keeps the lanterns."}}]}
            )

        monkeypatch.setenv("VEIL_OPENAI_BASE_URL", "http://127.0.0.1:1234")
        monkeypatch.setattr(LLM_MOD.urllib.request, "urlopen", openai_open)
        llm = LLM_MOD.generate_agent_output("mira", "Hello")
        assert llm["fallback"] is False
        assert llm.get("deferred_by_router") is not True
    else:
        llm = LLM_MOD.generate_agent_output("mira", "Hello")
        assert llm["fallback"] is True
        assert llm["deferred_by_router"] is True
        assert llm["router_holder"] == holder


def test_openai_llm_defers_when_ollama_holds_gpu(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VEIL_ROUTER_URL", "http://127.0.0.1:8795")
    monkeypatch.setenv("VEIL_LLM_BACKEND", "openai")
    monkeypatch.setattr(LLM_MOD.urllib.request, "urlopen", _router_status_opener("ollama"))
    llm = LLM_MOD.generate_agent_output("mira", "Hello")
    assert llm["fallback"] is True
    assert llm["deferred_by_router"] is True
    assert llm["router_holder"] == "ollama"


class _JsonResp:
    def __init__(self, payload) -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self) -> bytes:
        if isinstance(self._payload, (bytes, bytearray)):
            return bytes(self._payload)
        if isinstance(self._payload, str):
            return self._payload.encode("utf-8")
        return json.dumps(self._payload).encode("utf-8")


def test_router_malformed_comfy_field_fails_closed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VEIL_ROUTER_URL", "http://127.0.0.1:8795")
    monkeypatch.setenv("VEIL_LLM_BACKEND", "openai")
    monkeypatch.setenv("VEIL_TTS_URL", "http://127.0.0.1:8793")

    def fake_open(req, timeout=0):
        if str(req.full_url).endswith("/status"):
            return _JsonResp(
                {
                    "holder": "idle",
                    "released": True,
                    "comfy": {"art": {"state": "busy", "running": 1}},
                }
            )
        raise AssertionError(f"Unexpected live call after malformed Router comfy: {req.full_url}")

    monkeypatch.setattr(LLM_MOD.urllib.request, "urlopen", fake_open)
    status = LLM_MOD.check_router_status()
    assert status["ok"] is False
    assert status["holder"] == "unknown"

    adapter = TTS_MOD.VeilTTSAdapter(
        queue_path=tmp_path / "tts_queue.jsonl",
        tts_url="http://127.0.0.1:8793",
        router_url="http://127.0.0.1:8795",
    )
    tts_status = adapter.check_router_status()
    assert tts_status["ok"] is False
    assert tts_status["holder"] == "unknown"

    llm = LLM_MOD.generate_agent_output("mira", "Hello")
    assert llm["fallback"] is True
    assert llm["deferred_by_router"] is True
    assert llm["router_holder"] == "unknown"


def test_llm_malformed_backend_payloads_fall_back(monkeypatch) -> None:
    monkeypatch.delenv("VEIL_ROUTER_URL", raising=False)
    monkeypatch.setenv("VEIL_LLM_BACKEND", "ollama")
    monkeypatch.setattr(LLM_MOD.urllib.request, "urlopen", lambda *a, **k: _JsonResp([]))
    ollama_out = LLM_MOD.generate_agent_output("mira", "Hello")
    assert ollama_out["fallback"] is True
    health = LLM_MOD.check_health()
    assert health["ok"] is False

    monkeypatch.setattr(
        LLM_MOD.urllib.request,
        "urlopen",
        lambda *a, **k: _JsonResp({"models": ["qwen3:8b"]}),
    )
    health_strings = LLM_MOD.check_health()
    assert health_strings["ok"] is True
    assert health_strings["models"] == []

    monkeypatch.setenv("VEIL_LLM_BACKEND", "openai")
    monkeypatch.setenv("VEIL_OPENAI_BASE_URL", "http://127.0.0.1:1234")

    def openai_bad_choices(req, timeout=0):
        if str(req.full_url).endswith("/v1/models"):
            return _JsonResp({"data": [{"id": "local-model"}]})
        return _JsonResp({"choices": ["not-an-object"]})

    monkeypatch.setattr(LLM_MOD.urllib.request, "urlopen", openai_bad_choices)
    openai_out = LLM_MOD.generate_agent_output("mira", "Hello")
    assert openai_out["fallback"] is True


def test_voice_and_image_providers_fail_closed_on_malformed_or_busy_router(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(VOICE_PROV, "TTS_URL", "http://127.0.0.1:9911")
    monkeypatch.setattr(VOICE_PROV, "TTS_QUEUE_PATH", tmp_path / "tts_queue.jsonl")
    monkeypatch.setattr(IMAGE_PROV, "COMFYUI_URL", "http://127.0.0.1:8188")
    monkeypatch.setattr(IMAGE_PROV, "PROMPT_QUEUE_PATH", tmp_path / "scene_prompts.jsonl")
    monkeypatch.setenv("VEIL_ROUTER_URL", "http://127.0.0.1:8795")

    def malformed_tts(req, timeout=0):
        url = str(req.full_url)
        if url.endswith("/status"):
            return _JsonResp({"holder": "idle", "released": True, "comfy": []})
        if url.endswith("/speak"):
            return _JsonResp([])
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(VOICE_PROV.urllib.request, "urlopen", malformed_tts)
    voice = VOICE_PROV.generate_voice("mira", "Listen.")
    assert voice["mode"] == "queued-only"
    assert voice["live"] is None

    def busy_router(req, timeout=0):
        url = str(req.full_url)
        if url.endswith("/status"):
            return _JsonResp({"holder": "lmstudio", "released": False, "comfy": []})
        raise AssertionError(f"Live GPU/TTS call while holder=lmstudio: {url}")

    monkeypatch.setattr(VOICE_PROV.urllib.request, "urlopen", busy_router)
    monkeypatch.setattr(IMAGE_PROV.urllib.request, "urlopen", busy_router)
    deferred_voice = VOICE_PROV.generate_voice("mira", "Listen.")
    assert deferred_voice["mode"] == "queued-only"
    deferred_image = IMAGE_PROV.generate_scene_image("mira")
    assert deferred_image["mode"] == "queued-only"
    assert deferred_image["live"] is None

    def idle_comfy_list(req, timeout=0):
        url = str(req.full_url)
        if url.endswith("/status"):
            return _JsonResp({"holder": "idle", "released": True, "comfy": []})
        if url.endswith("/prompt"):
            return _JsonResp([])
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(IMAGE_PROV.urllib.request, "urlopen", idle_comfy_list)
    malformed_image = IMAGE_PROV.generate_scene_image("mira")
    assert malformed_image["mode"] == "queued-only"
    assert malformed_image["live"] is None


def test_intent_classifier_malformed_ollama_payload_falls_back(monkeypatch) -> None:
    monkeypatch.setattr(INTENT_MOD.urllib.request, "urlopen", lambda *a, **k: _JsonResp([]))
    result = INTENT_MOD.classify_intent("What lies beyond the lanterns?", use_llm=True)
    assert result["source"] == "heuristic"
    assert result["label"] in {
        "curious",
        "challenging",
        "shallow",
        "deep",
        "emotional",
        "hostile",
        "unclear",
    }

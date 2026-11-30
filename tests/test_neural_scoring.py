"""Batch 57: SNN/CLIP neural media selection 1:1 from the videos repo (media_scoring port + vendored NeuronExtractor)."""
import sys
import types

from app.adapters.vendor.nlp.neuron_extractor import NeuronExtractor
from app.services.media import discovery, scoring
from app.services.media.discovery import Candidate, MediaDiscovery


def test_compute_quality_score_portrait_fit():
    good = scoring.compute_quality_score({"width": 1080, "height": 1920})
    landscape = scoring.compute_quality_score({"width": 1920, "height": 1080})
    tiny = scoring.compute_quality_score({"width": 100, "height": 200})
    assert good == 1.0
    assert landscape < good  # wrong orientation is penalised
    assert 0.0 <= tiny < good
    assert scoring.compute_quality_score({"width": 0, "height": 0}) == 0.5  # unknown stays neutral


def test_rerank_pooled_candidates_dedupes_and_scores(monkeypatch):
    # CLIP unavailable -> neutral relevance, quality still ranks, canonical dedupe applies
    monkeypatch.setattr(scoring, "_get_clip_model", lambda *a, **k: (None, None, None))
    pool = {"a": [{"url": "https://x.example/one.jpg", "width": 1080, "height": 1920}],
            "b": [{"url": "https://x.example/one.jpg", "width": 500, "height": 500},  # same canonical url
                  {"url": "https://y.example/two.jpg", "width": 200, "height": 100}]}
    out = scoring.rerank_pooled_candidates("moon craters", pool, keyword_text="moon", top_k=5)
    assert len(out) == 2  # duplicate canonical url collapsed
    assert out[0]["url"] == "https://x.example/one.jpg"  # better quality first
    assert out[0]["_relevance_score"] == 0.5  # neutral fallback without CLIP


def test_rerank_excludes_used_urls(monkeypatch):
    monkeypatch.setattr(scoring, "_get_clip_model", lambda *a, **k: (None, None, None))
    pool = {"a": [{"url": "https://x.example/u1.jpg", "width": 1, "height": 1},
                  {"url": "https://x.example/u2.jpg", "width": 1, "height": 1}]}
    out = scoring.rerank_pooled_candidates("t", pool, used_urls={"https://x.example/u1.jpg"}, top_k=5)
    assert [i["url"] for i in out] == ["https://x.example/u2.jpg"]


def test_neuron_extractor_imports_without_optional_deps(monkeypatch):
    # Simulate no spacy/brian2 (the image now ships them): construction must still work with local signals off
    from app.adapters.vendor.nlp import neuron_extractor as nx
    monkeypatch.setattr(nx, "spacy", None)
    monkeypatch.setattr(nx, "SNN_AVAILABLE", False)
    ne = NeuronExtractor(url="http://127.0.0.1:1/api/generate")
    assert ne.nlp is None and ne.brain_simulator is None
    assert ne._compute_signals("moon landing", "crater") is None  # no spacy -> no local signals


def test_neuron_availability_probe_caches(monkeypatch):
    ne = NeuronExtractor(url="http://127.0.0.1:1/api/generate")
    assert ne.available(timeout=0.1) is False
    assert ne.available(timeout=0.1) is False  # cached, no second call


def test_neural_rerank_falls_back_to_heuristic_order_without_clip(settings, monkeypatch):
    monkeypatch.setattr(scoring, "_get_clip_model", lambda *a, **k: (None, None, None))
    d = MediaDiscovery(settings, None)
    cands = [Candidate(url="u1", download_url="u1", title="t", creator="", license="", attribution="",
                       source="s", width=10, height=10, score=0.9),
             Candidate(url="u2", download_url="u2", title="t", creator="", license="", attribution="",
                       source="s", width=10, height=10, score=0.1)]
    out = d._neural_rerank(type("S", (), {"id": "s1", "text": "moon"})(), "moon", cands, previous=[])
    assert [c.url for c in out] == ["u1", "u2"]  # heuristic order untouched


def test_neural_rerank_blends_clip_scores(settings, monkeypatch):
    monkeypatch.setattr(scoring, "_get_clip_model", lambda *a, **k: (object(), object(), "cpu"))
    def fake_rerank(narration_text, candidates_by_source, **kw):
        return [{"url": "u2", "_score": 0.99}, {"url": "u1", "_score": 0.01}]
    monkeypatch.setattr(scoring, "rerank_pooled_candidates", fake_rerank)
    d = MediaDiscovery(settings, None)
    cands = [Candidate(url="u1", download_url="u1", title="t", creator="", license="", attribution="",
                       source="s", width=10, height=10, score=0.9),
             Candidate(url="u2", download_url="u2", title="t", creator="", license="", attribution="",
                       source="s", width=10, height=10, score=0.1)]
    out = d._neural_rerank(type("S", (), {"id": "s1", "text": "moon"})(), "moon", cands, previous=[])
    assert [c.url for c in out] == ["u2", "u1"]  # CLIP scores flipped the order (0.5 blend)


def test_neural_rerank_error_keeps_order(settings, monkeypatch):
    monkeypatch.setattr(scoring, "_get_clip_model", lambda *a, **k: (object(), object(), "cpu"))
    def boom(*a, **k):
        raise RuntimeError("clip exploded")
    monkeypatch.setattr(scoring, "rerank_pooled_candidates", boom)
    d = MediaDiscovery(settings, None)
    d._note = lambda m: None
    cands = [Candidate(url="u1", download_url="u1", title="t", creator="", license="", attribution="",
                       source="s", width=10, height=10, score=0.9),
             Candidate(url="u2", download_url="u2", title="t", creator="", license="", attribution="",
                       source="s", width=10, height=10, score=0.1)]
    out = d._neural_rerank(type("S", (), {"id": "s1", "text": "m"})(), "m", cands, previous=[])
    assert [c.url for c in out] == ["u1", "u2"]

"""warm_model_async: a server loads the embedding model off the request path."""
from memee.engine import embeddings


def test_warmup_disabled_by_env(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_WARMUP", "0")
    assert embeddings.warm_model_async() is None


def test_warmup_loads_and_encodes_once(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_WARMUP", "1")
    calls = []
    monkeypatch.setattr(embeddings, "get_model", lambda: calls.append("load") or object())
    monkeypatch.setattr(embeddings, "_encode", lambda text, is_query: calls.append("encode"))
    t = embeddings.warm_model_async()
    t.join(5)
    assert calls == ["load", "encode"]


def test_warmup_swallows_load_failure(monkeypatch):
    monkeypatch.setenv("MEMEE_EMBED_WARMUP", "1")

    def boom():
        raise RuntimeError("no model")

    monkeypatch.setattr(embeddings, "get_model", boom)
    t = embeddings.warm_model_async()
    t.join(5)
    assert not t.is_alive()

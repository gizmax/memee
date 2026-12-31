"""Embedding model load options: eager attention on Apple MPS.

On torch MPS a single-text encode with SDPA attention returned a wrong
vector (cosine ~0.25 with the CPU result), deterministically, so stored
memories and queries were both wrong yet self-consistent. Eager attention
matches CPU; ``_model_load_kwargs`` asks for it whenever MPS is the device.
"""

from __future__ import annotations

from memee.engine import embeddings as E


def test_pinned_mps_gets_eager_attention(monkeypatch):
    monkeypatch.setenv(E.DEVICE_ENV, "mps")
    kw = E._model_load_kwargs()
    assert kw["device"] == "mps"
    assert kw["model_kwargs"] == {"attn_implementation": "eager"}


def test_pinned_cpu_keeps_defaults(monkeypatch):
    monkeypatch.setenv(E.DEVICE_ENV, "cpu")
    assert E._model_load_kwargs() == {"device": "cpu"}


def test_auto_device_follows_mps_availability(monkeypatch):
    import types

    monkeypatch.delenv(E.DEVICE_ENV, raising=False)
    fake = types.SimpleNamespace(
        backends=types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: True)),
        cuda=types.SimpleNamespace(is_available=lambda: False),
    )
    monkeypatch.setitem(__import__("sys").modules, "torch", fake)
    assert E._model_load_kwargs() == {"model_kwargs": {"attn_implementation": "eager"}}
    fake.backends.mps.is_available = lambda: False
    assert E._model_load_kwargs() == {}

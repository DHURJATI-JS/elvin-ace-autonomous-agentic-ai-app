"""Elvin's helper models share the GPU with the gateway's Gemma only when there is measured room.

Found live: with Gemma alone the gateway gave 36.7 tokens/s. Once Elvin started, its embedding model (8B, 18 layers)
and reranker went onto the same 16 GB card, Windows pushed 2.6 GB into system RAM (part of it Gemma's) and Gemma
fell to 2.9 tokens/s. The numbers below are the ones measured on that machine.
"""

from __future__ import annotations

import asyncio

import pytest

from app.services import gpu_memory

GIB = 2**30
LUID = "luid_0x00000000_0x0001394A_phys_0"
IGPU = "luid_0x00000000_0x00015638_phys_0"


class Proc:
    def __init__(self, pid: int):
        self.pid = pid

    def poll(self):
        return None


def _mem(used: float, shared: float, procs: dict[int, tuple[float, float]] | None = None, total: float = 15.92):
    return gpu_memory.GpuMemory(total=int(total * GIB), used=int(used * GIB), shared=int(shared * GIB),
                                procs={p: (int(d * GIB), int(s * GIB)) for p, (d, s) in (procs or {}).items()})


@pytest.fixture
def mgr(monkeypatch, tmp_path):
    from app.services import model_manager as mm_mod

    monkeypatch.setattr(mm_mod, "NEEDS_FILE", tmp_path / "gpu_needs.json")
    monkeypatch.setattr(mm_mod, "RUN_DIR", tmp_path)
    manager = mm_mod.ModelManager()
    manager._needs = {}
    manager.vram_total = int(15.92 * GIB)
    manager.gateway_model_up = True
    monkeypatch.setattr(mm_mod, "_estimate_need_mb", lambda name: {"embed": 3400, "rerank": 1160}[name])
    return manager


def _on_gpu(manager, name: str, pid: int):
    rt = manager.runtimes[name]
    rt.state, rt.device, rt.proc, rt.external = "running", "gpu", Proc(pid), False
    return rt


def test_the_counters_are_read_for_the_discrete_gpu_only():
    mem = gpu_memory.parse(
        16304 * gpu_memory.MIB,
        {IGPU: 0, LUID: int(13.73 * GIB)}, {IGPU: 5, LUID: int(2.59 * GIB)},
        {f"pid_10060_{LUID}": int(8.87 * GIB), f"pid_10060_{IGPU}": 999, f"pid_3508_{LUID}": int(1.98 * GIB)},
        {f"pid_10060_{LUID}": int(1.10 * GIB), f"pid_3508_{LUID}": int(1.16 * GIB)})
    assert mem.used == int(13.73 * GIB) and mem.shared == int(2.59 * GIB)
    assert mem.procs[10060] == (int(8.87 * GIB), int(1.10 * GIB))  # the integrated GPU's line is not added
    assert mem.free < 0  # 16.3 GB held on a 15.9 GB card: something spilled
    assert gpu_memory.parse(0, {}, {}, {}, {}) is None


def test_the_measured_squeeze_moves_the_embedding_model_off_and_keeps_the_reranker(mgr):
    _on_gpu(mgr, "embed", 3508)
    _on_gpu(mgr, "rerank", 33772)
    squeezed = _mem(13.73, 2.59, {10060: (8.87, 1.10), 3508: (1.98, 1.16), 33772: (1.13, 0.03)})
    assert not mgr.aux_fits_gpu("embed", squeezed)
    # Once the embedding model is on the CPU, the reranker has room (even before Gemma's spill comes back).
    mgr.runtimes["embed"].device, mgr.runtimes["embed"].proc = "cpu", None
    after = _mem(11.75, 1.43, {10060: (8.87, 1.10), 33772: (1.13, 0.03)})
    assert mgr.aux_fits_gpu("rerank", after)


def test_with_gemma_loaded_only_the_reranker_goes_on(mgr):
    for name in ("embed", "rerank"):
        mgr.runtimes[name].state, mgr.runtimes[name].device = "running", "cpu"
    gemma_only = _mem(10.62, 0.35)  # Gemma ~10 GB + the desktop ~3 GB
    assert mgr.aux_fits_gpu("rerank", gemma_only)
    with_reranker = _mem(11.75, 0.38)
    assert not mgr.aux_fits_gpu("embed", with_reranker)  # 3.4 GB more would leave less than 1 GB spare


def test_room_is_kept_for_gemma_while_it_loads(mgr):
    mgr.runtimes["embed"].state, mgr.runtimes["embed"].device = "running", "cpu"
    empty = _mem(3.3, 0.3)  # only the desktop: the gateway's model is (re)loading
    mgr.gateway_model_up = None  # cannot tell: no reserve
    assert mgr.aux_fits_gpu("embed", empty)
    mgr.gateway_model_up = False
    assert not mgr.aux_fits_gpu("embed", empty)  # 12.6 GB free - 10 GB for Gemma - 3.4 GB < 1 GB spare
    assert mgr.aux_fits_gpu("rerank", empty)


def test_no_counters_means_the_settings_decide(mgr, monkeypatch):
    monkeypatch.setattr(gpu_memory, "read", lambda total=0: None)
    assert mgr.aux_fits_gpu("embed") is True
    assert mgr.aux_fits_gpu("embed", _mem(1, 0, total=0)) is True


def test_a_placed_helper_keeps_its_place_through_small_changes(mgr):
    _on_gpu(mgr, "rerank", 33772)
    # 0.7 GB free now: not enough to place it (1 GB spare), enough to keep it (half of that).
    assert mgr.aux_fits_gpu("rerank", _mem(14.84, 0.38, {33772: (1.13, 0.03)}))
    mgr.runtimes["rerank"].device, mgr.runtimes["rerank"].proc = "cpu", None
    assert not mgr.aux_fits_gpu("rerank", _mem(13.71, 0.35))


def test_a_pinned_move_wins_over_a_fresh_decision(mgr, monkeypatch):
    from app.services import model_manager as mm_mod

    rt = mgr.runtimes["embed"]
    monkeypatch.setattr(mm_mod, "MANAGER", mgr)
    monkeypatch.setattr(mgr, "aux_on_gpu", lambda name: True)
    rt.pin_device = "cpu"
    assert mm_mod._aux_gpu(rt) is False
    rt.pin_device = None
    assert mm_mod._aux_gpu(rt) is True


def test_rebalance_moves_the_biggest_off_first_and_promotes_the_reranker_first(mgr, monkeypatch):
    from app.core.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "EMBED_GPU", True)
    monkeypatch.setattr(s, "RERANK_GPU", True)
    moves = []

    async def restart(name, device=None):
        moves.append((name, device))
        mgr.runtimes[name].device = device

    async def known():
        return True

    monkeypatch.setattr(mgr, "_restart", restart)
    monkeypatch.setattr(mgr, "refresh_gateway_model", known)
    _on_gpu(mgr, "embed", 1)
    _on_gpu(mgr, "rerank", 2)
    monkeypatch.setattr(mgr, "aux_fits_gpu", lambda name, mem=None: False)
    asyncio.run(mgr.rebalance_aux(promote=False))
    assert moves == [("embed", "cpu"), ("rerank", "cpu")]
    moves.clear()
    monkeypatch.setattr(mgr, "aux_fits_gpu", lambda name, mem=None: name == "rerank")
    asyncio.run(mgr.rebalance_aux())
    assert moves == [("rerank", "gpu")]
    # The watcher never promotes on its own: moves onto the GPU happen at start, restore and voice unload.
    mgr.runtimes["rerank"].device = "cpu"
    moves.clear()
    asyncio.run(mgr.rebalance_aux(promote=False))
    assert moves == []


def test_the_watcher_learns_needs_and_reacts_to_a_squeeze(mgr, monkeypatch):
    _on_gpu(mgr, "embed", 3508)
    _on_gpu(mgr, "rerank", 33772)
    squeezed = _mem(13.73, 2.59, {10060: (8.87, 1.10), 3508: (1.98, 1.16), 33772: (1.13, 0.03)})
    monkeypatch.setattr(gpu_memory, "read", lambda total=0: squeezed)
    calls = []

    async def rebalance(promote=True):
        calls.append(promote)

    monkeypatch.setattr(mgr, "rebalance_aux", rebalance)
    asyncio.run(mgr.check_gpu_memory())
    assert calls == [False]
    from app.services import model_manager as mm_mod

    assert mgr._needs[mm_mod._need_key("embed")] == int(3.14 * 1024)
    assert mm_mod.NEEDS_FILE.is_file() and mm_mod._load_needs() == mgr._needs


def test_total_vram_comes_from_llama_server(monkeypatch):
    import subprocess

    class Out:
        stdout = ""
        stderr = "Available devices:\n  Vulkan0: AMD Radeon RX 9060 XT (16304 MiB, 9951 MiB free)\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Out())
    gpu_memory._total_cache.pop("fake.exe", None)
    assert gpu_memory.total_vram("fake.exe") == 16304 * gpu_memory.MIB
    assert gpu_memory.total_vram("other.exe", configured_mb=8192) == 8192 * gpu_memory.MIB


def test_only_one_process_runs_the_model_servers(monkeypatch, tmp_path):
    """Two app processes with the project's .env killed and restarted each other's helpers every 10 s (found live,
    when a second instance started): the model servers belong to whichever process holds the lock."""
    import os

    from app.services import model_manager as mm_mod

    monkeypatch.setattr(mm_mod, "RUN_DIR", tmp_path)
    first = mm_mod._take_models_lock()
    assert first is not None
    assert mm_mod._take_models_lock() is None  # another holder (another process; here another handle) is refused
    os.close(first)
    again = mm_mod._take_models_lock()
    assert again is not None
    os.close(again)


def test_a_second_app_process_only_uses_the_model_servers(monkeypatch, tmp_path):
    import os

    from app.services import model_manager as mm_mod

    monkeypatch.setattr(mm_mod, "RUN_DIR", tmp_path)
    holder = mm_mod._take_models_lock()
    killed = []
    monkeypatch.setattr(mm_mod, "_kill_stale", killed.append)
    manager = mm_mod.ModelManager()

    async def quiet(*args, **kwargs):
        return None

    async def ready(rt):
        return True

    monkeypatch.setattr(manager, "refresh_gateway_state", quiet)
    monkeypatch.setattr(manager, "refresh_gateway_model", quiet)
    monkeypatch.setattr(manager, "_watch", quiet)
    monkeypatch.setattr(manager, "_ready", ready)
    released = []
    monkeypatch.setattr(manager, "_release_gpu", lambda by: released.append(by))
    try:
        asyncio.run(manager.start())
        assert manager.follower and all(rt.external for rt in manager.runtimes.values())
        assert manager.status()["follower"] is True
        with pytest.raises(mm_mod.FeatureUnavailable, match="main Elvin process"):
            asyncio.run(manager.ensure("flux"))  # never asks the gateway for the GPU
        assert killed == [] and released == []
    finally:
        os.close(holder)


def test_document_batches_shrink_when_embeddings_run_on_the_cpu(monkeypatch):
    """16 long documents per request took longer than the 120 s timeout on the CPU: every batch ran twice."""
    from app.services import model_manager as mm_mod
    from app.services import vectors

    rt = mm_mod.get_manager().runtimes["embed"]
    monkeypatch.setattr(rt, "external", False)
    monkeypatch.setattr(rt, "device", "cpu")
    assert vectors._document_batch() == 4
    monkeypatch.setattr(rt, "device", "gpu")
    assert vectors._document_batch() == 16


@pytest.mark.parametrize(("status", "down"), [(504, False), (502, True)])
def test_only_an_unreachable_embedder_pauses_query_embeddings(monkeypatch, status, down):
    from app.core.config import get_settings
    from app.services import llm, vectors

    s = get_settings()
    monkeypatch.setattr(s, "EMBEDDINGS_ENABLED", True)
    monkeypatch.setattr(s, "EMBEDDINGS_BACKEND", "openai")
    monkeypatch.setattr(vectors, "_embed_down_until", 0.0)

    class Slow:
        async def embed(self, texts, model=None):
            raise llm.LLMError("The AI service timed out." if status == 504 else "unreachable", status)

    monkeypatch.setattr(llm, "get_llm", lambda: Slow())
    assert asyncio.run(vectors._raw_embed(["a long document"])) is None
    assert (vectors._embed_down_until > 0) is down


def test_a_slow_embedder_never_holds_up_a_save(monkeypatch):
    """Live stress run: with the embeddings on the CPU, 24 of 26 note saves timed out after 60 s - each waited for
    its vector. Now a save waits SAVE_EMBED_TIMEOUT_S at most; the row keeps a NULL vector for the backfill."""
    import time

    from app.services import embed_backfill, vectors

    async def slow(texts, titles=None, batch=None):
        await asyncio.sleep(5)
        return [[0.1]] * len(texts)

    kicked = []
    monkeypatch.setattr(vectors, "embed_documents", slow)
    monkeypatch.setattr(embed_backfill, "kick", lambda: kicked.append(True))
    started = time.monotonic()
    assert asyncio.run(vectors.embed_documents_bounded(["a", "b"], timeout=0.05)) == [None, None]
    assert asyncio.run(vectors.embed_document_bounded("note", "Note", timeout=0.05)) is None
    assert time.monotonic() - started < 2 and len(kicked) == 2


def test_the_backfill_can_be_woken_up():
    from app.services import embed_backfill

    async def scenario() -> bool:
        embed_backfill._WAKE = asyncio.Event()
        embed_backfill.kick()
        return embed_backfill._WAKE.is_set()

    try:
        assert asyncio.run(scenario()) is True
    finally:
        embed_backfill._WAKE = None
    embed_backfill.kick()  # no loop running (tests, scripts): a no-op


def test_a_crashing_helper_is_not_restarted_forever(monkeypatch):
    """The watcher restarted a crashing helper every 10 seconds without end."""
    from app.services import model_manager

    mgr = model_manager.ModelManager.__new__(model_manager.ModelManager)
    mgr._aux_respawns = {}
    said: list[str] = []
    mgr._event = said.append
    mgr.runtimes = {"embed": type("RT", (), {"label": "Embeddings"})()}
    now = [1000.0]
    monkeypatch.setattr(model_manager.time, "monotonic", lambda: now[0])
    tries = []
    for _ in range(12):  # every 10 s
        tries.append(mgr._may_respawn("embed"))
        now[0] += 10
    assert tries[:4] == [True] * 4 and not any(tries[4:])
    assert len(said) == 1  # told once
    now[0] += 700
    assert mgr._may_respawn("embed")  # and tried again after the pause


def test_helpers_wait_until_gemma_is_whole_again(mgr, monkeypatch):
    """The reranker went back onto the GPU one second after a hand-over, into the room that Gemma's memory needed:
    1.6 GB of it stayed in system RAM, 3 tokens/s (measured 2026-12-20)."""
    from app.core.config import get_settings
    from app.services import resource_governor

    moves = []

    async def restart(name, device=None):
        moves.append((name, device))
        mgr.runtimes[name].device = device

    async def known():
        return True

    monkeypatch.setattr(get_settings(), "EMBED_GPU", False)
    monkeypatch.setattr(get_settings(), "RERANK_GPU", True)
    monkeypatch.setattr(mgr, "_restart", restart)
    monkeypatch.setattr(mgr, "refresh_gateway_model", known)
    monkeypatch.setattr(mgr, "_gateway_server_pid", lambda: 36552)
    for name in ("embed", "rerank"):
        rt = mgr.runtimes[name]
        rt.state, rt.device, rt.external = "running", "cpu", False
    sample = resource_governor.get_governor().sample
    monkeypatch.setattr(sample, "llm_tps", 3.0)
    monkeypatch.setattr(sample, "llm_baseline_tps", 32.0)
    now = [_mem(11.6, 2.05, {36552: (8.99, 1.60)})]
    monkeypatch.setattr(gpu_memory, "read", lambda total=0: now[0])
    asyncio.run(mgr.rebalance_aux())
    assert moves == [] and mgr.aux_on_gpu("rerank") is False
    asyncio.run(mgr.check_gpu_memory())
    assert moves == []
    now[0] = _mem(12.1, 1.0, {36552: (9.9, 0.7)})  # Windows has brought it back
    asyncio.run(mgr.check_gpu_memory())
    assert moves == [("rerank", "gpu")]
    moves.clear()
    asyncio.run(mgr.check_gpu_memory())  # once
    assert moves == []
    # it gets slow next to the reranker although the counters said there was room: off again, for an hour
    mgr.runtimes["rerank"].proc = Proc(19648)
    now[0] = _mem(12.7, 2.0, {36552: (9.5, 1.65), 19648: (1.2, 0.03)})
    asyncio.run(mgr.check_gpu_memory())
    assert moves == [("rerank", "cpu")]
    moves.clear()
    now[0] = _mem(12.1, 1.0, {36552: (9.9, 0.7)})
    asyncio.run(mgr.check_gpu_memory())
    assert moves == [] and mgr.aux_on_gpu("rerank") is False
    mgr._helpers_off_until = 0.0
    asyncio.run(mgr.check_gpu_memory())
    assert moves == [("rerank", "gpu")]
    # at its usual speed it needs nothing back, whatever the counters say
    now[0] = _mem(11.6, 2.05, {36552: (8.99, 1.60)})
    monkeypatch.setattr(sample, "llm_tps", 31.0)
    assert mgr.gemma_is_whole()

"""
Idle handling — give VRAM back while nobody is dictating, and be back in time
when someone starts.

blurtd sits idle most of the day, and the model would otherwise hold its
weights on the GPU the whole time. After BLURT_IDLE_UNLOAD_S without a decode
(default 300 s; 0 disables), the monitor here *parks* the engine (see
`park()` on each engine), which moves the weights to host RAM (Parakeet's
nvfp4 is dropped and reloaded instead). VRAM falls to the CUDA context (~0.6 GB on an RTX 5090), which stays: only
ending the process releases that, and starting a fresh one costs 25-35 s before
the first transcript, which is no way to answer a hotkey.

The restore starts the moment a client shows up — a WebSocket connects, a
dictation starts, an upload arrives — not when the first decode needs it. The
client streams audio straight away and the VAD buffers it until a segment is
long enough to decode, so the restore (a 0.1-0.2 s copy back to the GPU,
measured on an RTX 5090) is over before the user's first words are.
A decode that does arrive early just waits on the engine lock.

Also here: the start-up warm-up. The first decode in a fresh process is slow on
every engine — 11-16 s on the 5090 while CUDA loads kernels and the libraries
pick their algorithms, against 0.1-0.25 s afterwards — so one silent decode at
start-up moves that wait off the first dictation. A park does not undo it: the
process keeps its warm CUDA state, and the first decode after a restore is as
fast as any other.
"""

from __future__ import annotations

import asyncio
import ctypes
import time

import numpy as np

from server.asr import SAMPLE_RATE

# The restore wake() kicked off, so a burst of connections starts only one.
_restore: asyncio.Future | None = None


def _asr():
    # Read at call time: `blurtd --engine` rebinds server.app.asr after import,
    # and the test suite swaps in a stub.
    from server.app import asr
    return asr


def wake():
    """A client is here: mark the engine used, and restore it now if it is parked.

    Must be called from the event loop. Returns immediately; the restore runs in
    a worker thread. A failure is only logged — the decode that follows calls
    load() itself and reports the real error to the client that asked.
    """
    global _restore
    asr = _asr()
    asr.last_used = time.monotonic()
    if not asr.is_parked or (_restore is not None and not _restore.done()):
        return
    _restore = asyncio.get_running_loop().run_in_executor(None, _restore_now, asr)


def _restore_now(asr):
    try:
        asr.load()
    except Exception as e:
        print(f"[blurtd] warn: restoring the model failed: {e}", flush=True)


async def monitor(idle_s: float):
    """Park the engine once it has gone `idle_s` seconds without being used.

    Runs for the life of the app (started from its lifespan). Polls rather than
    arming a timer per decode: a few wake-ups a minute against a timeout of
    minutes costs nothing and needs no bookkeeping on the decode path.
    """
    poll = max(1.0, min(30.0, idle_s / 4))
    while True:
        await asyncio.sleep(poll)
        asr = _asr()
        if not asr.is_loaded:
            continue
        cutoff = time.monotonic() - idle_s
        if asr.last_used > cutoff:
            continue
        try:
            # `cutoff` again inside the engine lock, so a decode that slipped in
            # since the check above cancels the park instead of losing its model.
            parked = await asyncio.to_thread(asr.park, cutoff)
        except Exception as e:
            print(f"[blurtd] warn: idle park failed: {e}", flush=True)
            continue
        if parked:
            await asyncio.to_thread(trim_host_heap)
            print(f"[blurtd] idle {idle_s:.0f}s — model parked, VRAM released "
                  "(restores on the next connection)", flush=True)


def trim_host_heap():
    """Hand glibc's freed heap pages back to the OS.

    A park frees the model's GPU-side bookkeeping and decode scratch on the host
    into malloc's free lists, where it still counts as resident; malloc_trim
    returns it. A no-op where there is no glibc.
    """
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def warm_up(asr):
    """Decode one second of silence so the first real dictation is not the slow one."""
    t0 = time.time()
    try:
        asr.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))
        asr.release_cache()
    except Exception as e:  # a failed warm-up must not stop the server starting
        print(f"[asr] warn: warm-up decode failed: {e}", flush=True)
        return
    print(f"[asr] warmed up in {time.time()-t0:.1f}s", flush=True)

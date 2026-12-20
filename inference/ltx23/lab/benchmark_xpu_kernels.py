"""Tiny, model-free BF16 XPU SDPA/Inductor probe. Not an LTX benchmark."""
import contextlib
import json
import statistics
import time

import torch
import torch.nn.functional as f
from torch.nn.attention import SDPBackend, sdpa_kernel

GiB = 1024**3
assert torch.version.cuda is None and torch.version.hip is None
assert torch.xpu.is_available() and torch.xpu.device_count() == 1
device = torch.device('xpu', 0)
props = torch.xpu.get_device_properties(device)
free, total = torch.xpu.mem_get_info(device)
assert ('B70' in props.name or '0xe223' in props.name.lower()) and free >= 22 * GiB and total >= 31 * GiB
assert total == props.total_memory or abs(total - props.total_memory) < 512 * 1024**2
torch.xpu.set_per_process_memory_fraction((5 * GiB / 4) / total, device)
torch.xpu.reset_peak_memory_stats(device)


def emit(case, **facts):
    print(json.dumps({'case': case, **facts}), flush=True)


def timed(fn, *args):
    torch.xpu.synchronize(device)
    t = time.perf_counter()
    result = fn(*args)
    torch.xpu.synchronize(device)
    assert result.device.type == 'xpu' and result.dtype == torch.bfloat16
    return result, (time.perf_counter() - t) * 1000


def peak():
    s = torch.xpu.memory_stats(device)
    return {'peak_allocated_bytes': s['allocated_bytes.all.peak'], 'peak_reserved_bytes': s['reserved_bytes.all.peak']}


def clean():
    torch.xpu.synchronize(device)
    torch.xpu.empty_cache()
    torch.xpu.reset_peak_memory_stats(device)


def attn(q, k, v):
    return f.scaled_dot_product_attention(q, k, v, dropout_p=0.0)


def inputs(tokens):
    # Hypothesis-only token shapes; no checkpoint or model block is loaded.
    return tuple(torch.randn((1, 16, tokens, 128), dtype=torch.bfloat16, device=device) for _ in range(3))


emit('device', torch=str(torch.__version__), name=props.name, initial_free_bytes=free, total_bytes=total, allocator_cap_bytes=5*GiB/4, total_probe_budget_bytes=2*GiB)
with torch.inference_mode():
    q, k, v = inputs(256)
    with sdpa_kernel(SDPBackend.MATH):
        reference = f.scaled_dot_product_attention(q.float(), k.float(), v.float())
    for name, backend in [('auto', None), ('flash', SDPBackend.FLASH_ATTENTION), ('efficient', SDPBackend.EFFICIENT_ATTENTION), ('math', SDPBackend.MATH)]:
        try:
            with sdpa_kernel(backend) if backend is not None else contextlib.nullcontext():
                result, first = timed(attn, q, k, v)
                err = (result.float() - reference).abs().max().item()
                assert torch.isfinite(result).all().item() and err < .04
                warm = [timed(attn, q, k, v)[1] for _ in range(8)]
            emit('eager-sdpa', backend=name, tokens=256, first_ms=first,warm_median_ms=statistics.median(warm),max_abs_error=err, **peak())
        except Exception as e:
            emit('eager-sdpa-unavailable', backend=name, error=type(e).__name__, reason=str(e).splitlines()[0][:220])
        clean()
    del q, k, v, reference
    q, k, v = inputs(2304)
    reference, first = timed(attn, q, k, v)
    assert torch.isfinite(reference).all().item()
    eager = statistics.median(timed(attn, q, k, v)[1] for _ in range(8))
    emit('eager-sdpa', backend='auto', tokens=2304, first_ms=first, warm_median_ms=eager, **peak())
    clean()
    for mode in ('default','reduce-overhead'):
        try:
            torch.compiler.reset()
            setup = time.perf_counter()
            compiled = torch.compile(attn, backend='inductor', mode=mode, fullgraph=True)
            setup_ms = (time.perf_counter()-setup)*1000
            result, first = timed(compiled,q,k,v)
            err = (result.float()-reference.float()).abs().max().item()
            assert torch.isfinite(result).all().item() and err < .04
            warm = [timed(compiled,q,k,v)[1] for _ in range(8)]
            emit('compiled-sdpa', mode=mode, tokens=2304, backend='inductor', wrapper_setup_ms=setup_ms,
                 first_compile_and_run_ms=first, warm_median_ms=statistics.median(warm), max_abs_error=err, **peak())
        except Exception as e:
            emit('compiled-sdpa-unavailable',mode=mode,error=type(e).__name__,reason=str(e).splitlines()[0][:240])
        clean()
emit('complete', no_model_loaded=True)

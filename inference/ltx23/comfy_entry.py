import json,os,runpy,sys,time,resource
from pathlib import Path
import torch
from gpu_telemetry import write_sample

root=Path('/llm/ComfyUI'); sys.path.insert(0,str(root)); os.chdir(root)
mode=sys.argv.pop(1); assert mode in ('audit','gpu')
assert torch.version.cuda is None and torch.version.hip is None, (torch.version.cuda,torch.version.hip)
if mode=='gpu':
    assert torch.xpu.is_available() and torch.xpu.device_count()==1, 'no uniquely selected Intel XPU'
    dev=torch.device('xpu',0); props=torch.xpu.get_device_properties(dev)
    assert 'B70' in props.name or '0xe223' in props.name.lower(),f'unexpected GPU {props.name}'
    free,total=torch.xpu.mem_get_info(dev)
    assert free>=18*2**30 and total>=31*2**30, f'VRAM admission FAILED: free={free} total={total}'
    cap=min(16*2**30, free-6*2**30)
    assert cap>0
    torch.xpu.set_per_process_memory_fraction(cap/total,dev)
    print(f'GPU_GATE_PASS name={props.name} free={free} total={total} torch_cap={cap}',flush=True)
    a=torch.arange(64*64,dtype=torch.float32,device=dev).view(64,64).mul_(.0001).to(torch.bfloat16)
    q=a.view(1,1,64,64)
    out=torch.nn.functional.scaled_dot_product_attention(q,q,q)
    assert torch.isfinite(a@a).all().item() and torch.isfinite(out).all().item() and out.device.type=='xpu'
    del a,q,out; torch.xpu.synchronize(dev); torch.xpu.empty_cache(); torch.xpu.reset_peak_memory_stats(dev)
    print('BF16_GEMM_SDPA_PASS',flush=True)
    from comfy import options
    options.enable_args_parsing()
    from comfy import model_management as mm
    assert mm.get_torch_device().type == 'xpu', mm.get_torch_device()
    original=mm.get_free_memory
    def effective_free(device=None, torch_free_too=False):
        device=device or dev
        if torch.device(device).type!='xpu': return original(device,torch_free_too)
        free,_=torch.xpu.mem_get_info(dev); s=torch.xpu.memory_stats(dev)
        reserved=s['reserved_bytes.all.current']; active=s['active_bytes.all.current']; cached=max(0,reserved-active)
        # Account for other clients and the local allocator cap in Comfy's placement decisions.
        safe=min(max(0,free),max(0,cap-reserved))+cached
        # Comfy retains an additional safety reserve in placement; the cap is independent.
        return (safe,min(cached,safe)) if torch_free_too else safe
    mm.get_free_memory=effective_free
    mm.text_encoder_device=lambda:dev
    assert mm.vae_device().type=='xpu'
    seen=set()
    def phase(name):
        s=torch.xpu.memory_stats(dev)
        peak=s.get('reserved_bytes.all.peak',0); used=s.get('allocated_bytes.all.current',0)
        f,total_bytes=torch.xpu.mem_get_info(dev)
        if 'LTX_GPU_TELEMETRY' in os.environ:
            write_sample(Path(os.environ['LTX_GPU_TELEMETRY']), {
                'backend': 'intel-xpu', 'device_name': props.name, 'stage': name,
                'free_bytes': f, 'total_bytes': total_bytes, 'torch_allocated_bytes': used,
                'torch_peak_reserved_bytes': peak,
            })
        if f < 4*2**30:
            raise RuntimeError(f'Less than 4 GiB global B70 headroom before {name}')
        print(f'PHASE {name} alloc_bytes={used} peak_torch_reserved_bytes={peak} global_free_bytes={f} rss_kib={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}',flush=True)
    phase('admitted')
    def look(xs, result):
        if isinstance(xs,torch.Tensor):
            if getattr(xs,'is_nested',False):
                for x in xs.unbind(): look(x,result)
            else: result.add(xs.device.type)
        elif isinstance(xs,(tuple,list)):
            for x in xs: look(x,result)
        elif isinstance(xs,dict):
            for x in xs.values(): look(x,result)
    def hook(m,args):
        t=type(m); k=t.__name__; mod=t.__module__
        is_key=(k in {'Gemma3_12B','LTXAVModel','BasicAVTransformerBlock'} or (k=='Decoder' and 'lightricks' in mod) or ('vocoder' in mod.lower() and 'lightricks' in mod))
        if not is_key: return
        inputs=set();look(args,inputs)
        if inputs and inputs!={'xpu'}:
            raise RuntimeError(f'no CPU model compute permitted: {mod}.{k} args on {inputs}')
        if inputs and (mod,k) not in seen:
            seen.add((mod,k)); phase(f'{k} inputs={sorted(inputs)}')
    torch.nn.modules.module.register_module_forward_pre_hook(hook)
    from comfy import sd
    vae_decode=sd.VAE.decode
    vae_decode_tiled=sd.VAE.decode_tiled
    def wrap(fn,meth):
        def guarded(self,*aa,**kw):
            assert self.device.type=='xpu',f'{meth} VAE on {self.device}'
            phase(meth+'_START:'+type(self.first_stage_model).__name__)
            val=fn(self,*aa,**kw)
            torch.xpu.synchronize(dev);phase(meth+'_END:'+type(self.first_stage_model).__name__)
            return val
        return guarded
    sd.VAE.decode=wrap(vae_decode,'VAE')
    sd.VAE.decode_tiled=wrap(vae_decode_tiled,'TILED_VAE')
else:
    assert not torch.xpu.is_available(),'CPU audit must not see a GPU'
    print('CPU_ONLY_AUDIT torch',torch.__version__,flush=True)
runpy.run_path(str(root/'main.py'),run_name='__main__')

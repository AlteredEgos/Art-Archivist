"""Bounded read-only batch for gallery-sized, indexed thumbnails."""
import multiprocessing as mp
import tempfile
import time
from pathlib import Path
from artarchivist import cached_preview as api

MAX_ITEMS = 6
MAX_EDGE = 256
MAX_BYTES = MAX_ITEMS * MAX_EDGE * MAX_EDGE * 4
class Collector:
    def send(self,result): self.result=result
    def close(self): pass

def child(database, root, items, limits, deadline, stopped, root_out, tx):
    try:
        for index,(target,edge) in enumerate(items):
            if stopped.is_set() or time.monotonic() >= deadline: break
            collector=Collector()
            api._cache_helper(database,target,root,edge,limits,deadline,stopped,str(Path(root_out)/str(index)),collector,
                              normalized_ceiling=MAX_EDGE**2*4)
            tx.send((index,collector.result))
    finally:
        tx.close()

def read_batch(database,root,items,cancel_event=None):
    items=tuple(items)
    if not 1<=len(items)<=MAX_ITEMS or any(type(t) is not api.CachedTarget or type(e) is not int or not 32<=e<=MAX_EDGE for t,e in items):
        raise ValueError('Batch requires 1–6 gallery-sized typed requests')
    if len(set(items))!=len(items):raise ValueError('Duplicate batch request')
    def fallback(status,message,clean=True):
        return [api.CachedResult(status,message,t,requested_edge=e,cleanup_complete=clean) for t,e in items]
    with api._OWNERSHIP_LOCK:
        for pid,(p,tmp) in list(api._ORPHANS.items()):
            if not p.is_alive():
                p.join(0);tmp.cleanup();del api._ORPHANS[pid]
        if api._ORPHANS:return fallback('cleanup_failed','Earlier reader remains owned',False)
    if cancel_event is not None and cancel_event.is_set():return fallback('cancelled','Cancelled before launch')
    limits=api.CacheReadLimits()
    ctx=mp.get_context('spawn');stopped=ctx.Event();rx,tx=ctx.Pipe(False)
    tmp=tempfile.TemporaryDirectory(prefix='artarchivist-thumbnail-batch-')
    output=Path(tmp.name).resolve(strict=True)
    deadline=time.monotonic()+limits.timeout_seconds
    proc=ctx.Process(target=child,args=(Path(database),Path(root),items,limits,deadline,stopped,str(output),tx))
    results=[];aggregate=0;failure=('refused','Reader exited before completing the batch')
    try:
        owner=api.current_session(database)
        proc.start()
        if owner is not None:owner.retain_process(proc)
        tx.close()
        while len(results)<len(items):
            if cancel_event is not None and cancel_event.is_set():
                failure=('cancelled','Batch cancelled');break
            if time.monotonic()>=deadline:
                failure=('timeout','Batch timed out');break
            if not rx.poll(.025):
                if not proc.is_alive():break
                continue
            try:i,v=rx.recv()
            except EOFError:break
            if type(i) is not int or i!=len(results) or not isinstance(v,dict):raise ValueError('Unexpected batch reply')
            t,e=items[i];pixels=b''
            if v['status']=='ready':
                w,h=v['width'],v['height']
                if not (type(w) is int and type(h) is int and 0<w and 0<h and w*h*4<=MAX_EDGE**2*4):
                    raise ValueError('Normalized size exceeds gallery bounds')
                pixels=api.read_bounded_cache_file(output/str(i),min(MAX_EDGE**2*4,MAX_BYTES-aggregate))
                if len(pixels)!=w*h*4:raise ValueError('Unexpected normalized size')
                aggregate+=len(pixels)
            enforced,note=v.get('enforcement',(False,'Worker enforcement not reported'))
            results.append(api.CachedResult(v['status'],v['message'],t,width=v.get('width',0),height=v.get('height',0),
                           requested_edge=e,cache_edge=v.get('cache_edge',0),pixels=pixels,
                           entries_examined=v.get('entries_examined',0),catalog_drift=v.get('catalog_drift',False),
                           address_space_enforced=enforced,address_space_note=note))
        proc.join(.1)
    except (OSError,RuntimeError,ValueError,KeyError,TypeError) as exc:
        results=[];failure=('refused',f'Batch reader failed: {type(exc).__name__}: {exc}')
    finally:
        stopped.set()
        if proc.pid is not None and proc.is_alive():proc.terminate();proc.join(1)
        if proc.pid is not None and proc.is_alive():proc.kill();proc.join(1)
        rx.close();tx.close()
        clean=proc.pid is None or not proc.is_alive()
        if clean:tmp.cleanup()
        else:
            with api._OWNERSHIP_LOCK:api._ORPHANS[proc.pid]=(proc,tmp)
    if not clean:return fallback('cleanup_failed','Batch reader remains owned',False)
    if cancel_event is not None and cancel_event.is_set():return fallback('cancelled','Batch cancelled')
    if time.monotonic()>=deadline:return fallback('timeout','Batch timed out')
    if len(results)!=len(items):return fallback(*failure)
    return results

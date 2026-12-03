async def run_in_threadpool(fn, *a, **k):
    return fn(*a, **k)

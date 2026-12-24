import asyncio

from app.snapshot_capacity import SnapshotCapacityMiddleware


def test_slow_streams_hold_one_slot_until_final_send_and_leave_health_independent():
    async def scenario():
        entered=[];release=asyncio.Event();active=0;peak=0
        async def app(scope,receive,send):
            nonlocal active,peak
            if scope['path']=='/health': entered.append('health');return
            active+=1;peak=max(peak,active);entered.append(scope['id'])
            await send({'type':'http.response.start','status':200,'headers':[]})
            await send({'type':'http.response.body','body':b'full report','more_body':True})
            await release.wait()
            await send({'type':'http.response.body','body':b'end','more_body':False})
            active-=1
        middleware=SnapshotCapacityMiddleware(app,capacity=1)
        async def send(message): pass
        async def receive(): return {'type':'http.request','body':b''}
        first=asyncio.create_task(middleware({'type':'http','path':'/api/portal-dashboard','id':'first'},receive,send))
        await asyncio.sleep(.01)
        second=asyncio.create_task(middleware({'type':'http','path':'/api/portal-dashboard','id':'second'},receive,send))
        await middleware({'type':'http','path':'/health'},receive,send)
        await asyncio.sleep(.04)
        assert entered==['first','health']
        release.set();await asyncio.gather(first,second)
        assert entered==['first','health','second'] and peak==1
    asyncio.run(scenario())


def test_cancelled_stream_and_cancelled_waiter_never_leak_slots():
    async def scenario():
        entered=asyncio.Event()
        async def app(scope,receive,send): entered.set();await asyncio.Event().wait()
        async def send(message): pass
        async def receive(): return {}
        middleware=SnapshotCapacityMiddleware(app,capacity=1)
        scope={'type':'http','path':'/api/portal-dashboard'}
        first=asyncio.create_task(middleware(scope,receive,send));await entered.wait()
        waiter=asyncio.create_task(middleware(scope,receive,send));await asyncio.sleep(.01)
        waiter.cancel()
        try: await waiter
        except asyncio.CancelledError: pass
        first.cancel()
        try: await first
        except asyncio.CancelledError: pass
        assert middleware.slots.acquire(blocking=False)
        assert not middleware.slots.acquire(blocking=False)
        middleware.slots.release()
    asyncio.run(scenario())


def test_queue_timeout_is_explicit_retryable_and_does_not_build_a_snapshot():
    async def scenario():
        async def app(*a): raise AssertionError('Do not build while occupied')
        middleware=SnapshotCapacityMiddleware(app,capacity=1,wait_seconds=0)
        middleware.slots.acquire()
        messages=[]
        async def receive(): return {}
        async def send(message): messages.append(message)
        await middleware({'type':'http','path':'/api/portal-dashboard'},receive,send)
        assert messages[0]['status']==503
        assert (b'retry-after',b'3') in messages[0]['headers']
        middleware.slots.release()
    asyncio.run(scenario())


def test_send_failure_releases_capacity():
    async def scenario():
        async def app(scope,receive,send): await send({'type':'http.response.body','body':b'x'})
        async def receive(): return {}
        async def send(message): raise OSError('synthetic disconnected client')
        middleware=SnapshotCapacityMiddleware(app)
        try: await middleware({'type':'http','path':'/api/portal-dashboard'},receive,send)
        except OSError: pass
        assert middleware.slots.acquire(blocking=False)
        assert middleware.slots.acquire(blocking=False)
        assert not middleware.slots.acquire(blocking=False)
        middleware.slots.release()
        middleware.slots.release()
    asyncio.run(scenario())


def test_default_capacity_is_two_and_holds_third_until_a_stream_finishes():
    async def scenario():
        entered=[]
        release=asyncio.Event()
        async def app(scope,receive,send):
            entered.append(scope['id'])
            await release.wait()
        async def receive(): return {}
        async def send(message): pass
        middleware=SnapshotCapacityMiddleware(app)
        tasks=[asyncio.create_task(middleware({'type':'http','path':'/api/portal-dashboard','id':i},receive,send)) for i in range(3)]
        await asyncio.sleep(.04)
        assert entered==[0,1]
        release.set()
        await asyncio.gather(*tasks)
        assert entered==[0,1,2]
    asyncio.run(scenario())

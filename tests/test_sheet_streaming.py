import gzip
import io
import json

import pytest
import requests
from urllib3.response import HTTPResponse

from app.config import Settings
from app.sheet_store import SheetStore


def test_stream_scope_preserves_late_rows_reports_unicode_and_never_uses_whole_body(monkeypatch):
    report='Español ñ 漢字 🙂\n' * 6000
    rows=[]
    for i in range(1080):
        row=['']*46
        row[0],row[1],row[22],row[45]=str(i),'owner@example.invalid' if i>=1061 else 'other@example.invalid','Nuevo',json.dumps({'text':report if i==1079 else str(i)},ensure_ascii=False)
        rows.append(row)
    payload=json.dumps({'values':rows},ensure_ascii=False).encode()
    class Response:
        status_code=200;closed=False
        raw=HTTPResponse(body=io.BytesIO(gzip.compress(payload)),headers={'content-encoding':'gzip'},preload_content=False,decode_content=False)
        def json(self): raise AssertionError('Full response JSON forbidden')
        def raise_for_status(self): pass
        def close(self): self.closed=True;self.raw.close()
    response=Response()
    class Session:
        closed=False
        def get(self,url,**kwargs):
            assert kwargs['stream'] is True and 'A2%3AAT' in url
            return response
        def close(self): self.closed=True
    session=Session()
    store=SheetStore(Settings(_env_file=None,google_sheet_id='synthetic'))
    store.enable_read_cache();monkeypatch.setattr(store,'_session',lambda:session)
    leads=store.recent_prospects(' OWNER@example.invalid\n',limit=1000)
    assert len(leads)==19 and leads[0]['execution_id']=='1079'
    assert leads[-1]['execution_id']=='1061' and leads[0]['dossier']['text']==report
    assert not store._read_cache
    assert response.closed and session.closed


@pytest.mark.parametrize('failure',['http','invalid_json','network'])
def test_stream_errors_close_transports_and_do_not_return_partial_table(monkeypatch,failure):
    class Response:
        closed=False;status_code=400 if failure=='http' else 200
        raw=io.BytesIO(b'{"values":[["first"]],broken}')
        def raise_for_status(self):
            if self.status_code==400: raise requests.HTTPError('synthetic')
        def close(self): self.closed=True
    response=Response()
    class Session:
        closed=False
        def get(self,*a,**k):
            if failure=='network': raise requests.ConnectionError('synthetic')
            return response
        def close(self): self.closed=True
    session=Session();store=SheetStore(Settings(_env_file=None,google_sheet_id='synthetic'))
    monkeypatch.setattr(store,'_session',lambda:session)
    with pytest.raises(Exception): list(store._iter_values("'Prospeccion'!A2:AT"))
    assert session.closed and (failure=='network' or response.closed)


def test_latest_execution_only_decodes_the_selected_trace_and_keeps_deduplication(monkeypatch):
    store=SheetStore(Settings(_env_file=None))
    rows=[]
    for i in range(999):
        row=['']*27;row[0],row[11],row[22]=str(i),'ONB-A' if i%2 else 'ONB-B',json.dumps([{'text':str(i)}]);rows.append(row)
    # A newer duplicate under another source supersedes the older global ID.
    rows.append([*rows[-2][:11],'ONB-C',*rows[-2][12:]])
    monkeypatch.setattr(store,'_get',lambda _:rows)
    expected=next(x for x in store.recent_executions(None,1000) if x['onboarding_id']=='ONB-A')
    original=SheetStore._execution_from_row.__func__;decoded=[]
    def decode(cls,row): decoded.append(row[0]);return original(cls,row)
    monkeypatch.setattr(SheetStore,'_execution_from_row',classmethod(decode))
    assert store.latest_execution_for_onboarding('ONB-A')==expected
    assert len(decoded)==1


def test_stream_retry_closes_429_before_backoff_and_does_not_repeat_partial_reads(monkeypatch):
    order=[]
    class Response:
        def __init__(self,status): self.status_code=status;self.raw=io.BytesIO(b'{"values":[["ok"]]}')
        def raise_for_status(self): assert self.status_code==200
        def close(self): order.append(f'close-response-{self.status_code}')
    statuses=iter([429,200])
    class Session:
        def get(self,*a,**k): return Response(next(statuses))
        def close(self): order.append('close-session')
    store=SheetStore(Settings(_env_file=None,google_sheet_id='synthetic'))
    monkeypatch.setattr(store,'_session',Session)
    monkeypatch.setattr('app.sheet_store.time.sleep',lambda seconds:order.append(('backoff',seconds)))
    assert list(store._iter_values("'Prospeccion'!A2:AT"))==[['ok']]
    assert order==['close-response-429','close-session',('backoff',1.5),'close-response-200','close-session']


@pytest.mark.parametrize('operation',['get','update','append','properties','batch'])
@pytest.mark.parametrize('failure',[False,True])
def test_all_sheet_operations_close_without_repeating_writes(monkeypatch,operation,failure):
    calls=[];closed=[]
    error=requests.HTTPError('synthetic acknowledged operation error')
    class Response:
        status_code=400 if failure else 200
        def raise_for_status(self):
            if failure: raise error
        def json(self): return {'values':[['original ñ\ntext']],'sheets':[]}
        def close(self): closed.append('response')
    class Session:
        def get(self,*a,**k): calls.append(('get',a,k));return Response()
        def put(self,*a,**k): calls.append(('put',a,k));return Response()
        def post(self,*a,**k): calls.append(('post',a,k));return Response()
        def close(self): closed.append('session')
    store=SheetStore(Settings(_env_file=None,google_sheet_id='synthetic'))
    monkeypatch.setattr(store,'_session',Session)
    invoke={'get':lambda:store._get("'Data'!A1:B2"),'update':lambda:store._update("'Data'!A1:B2",[['original ñ\ntext']]),
            'append':lambda:store._append("'Data'!A:B",[['original ñ\ntext']]),'properties':store._sheet_properties,
            'batch':lambda:store._batch_update([{'fixture':'not a real write'}])}[operation]
    if failure:
        with pytest.raises(requests.HTTPError) as caught: invoke()
        assert caught.value is error
    else: invoke()
    assert len(calls)==1 and closed==['response','session']
    if operation in {'update','append'}:
        assert calls[0][2]['json']['values']==[['original ñ\ntext']]
    if operation=='append':
        assert calls[0][2]['params']=={'valueInputOption':'USER_ENTERED','insertDataOption':'INSERT_ROWS'}


def test_cleanup_failure_does_not_turn_successful_append_into_retryable_failure(monkeypatch):
    calls=[]
    class Response:
        def raise_for_status(self): pass
        def close(self): raise OSError('synthetic cleanup error')
    class Session:
        def post(self,*a,**k): calls.append(k);return Response()
        def close(self): raise OSError('synthetic cleanup error')
    store=SheetStore(Settings(_env_file=None,google_sheet_id='synthetic'))
    monkeypatch.setattr(store,'_session',Session)
    store._append("'Data'!A:B",[['one acknowledged write']])
    assert len(calls)==1

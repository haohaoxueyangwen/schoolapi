import json
import os
import subprocess
import threading

import pytest
from werkzeug.serving import make_server

from app import create_app
from config import Config
from provider import genai
from provider.response_state import ResponseStore
from tests.test_thinking import Reply, Token


MODEL = "DeepSeek-V4.1-Flash"


def events(response):
    return [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines() if line.startswith('data: ')]


def text_of(response):
    return ''.join(p['text'] for item in response['output'] if item['type']=='message' for p in item['content'] if p['type']=='output_text')


@pytest.mark.parametrize('stream', [False, True])
def test_text_stream_events_usage_and_stored_retrieval(monkeypatch, stream):
    posted=[]
    monkeypatch.setattr(genai.requests, 'post', lambda *a, **k: posted.append(k['json']) or Reply('真实回复'))
    client=create_app(Config(Token(), request_interval=0)).test_client()
    result=client.post('/v1/responses', json={'model':MODEL,'input':'测试','stream':stream,'instructions':'本轮要求'})
    assert result.status_code==200
    if stream:
        data=events(result)
        assert [e['sequence_number'] for e in data]==list(range(len(data)))
        assert data[0]['type']=='response.created' and data[-1]['type']=='response.completed'
        assert any(e['type']=='response.output_text.delta' and e['delta']=='真实回复' for e in data)
        assert any(e['type']=='response.reasoning_summary_text.delta' for e in data)
        body=data[-1]['response']
    else: body=result.json
    assert text_of(body)=='真实回复' and body['status']=='completed' and 'choices' not in body
    assert body['usage']['input_tokens']>0 and body['usage']['output_tokens']>0
    assert body['schoolapi_usage']['is_estimate']
    assert len(posted)==1 and posted[0]['chatInfo']=='测试'
    assert posted[0]['messages']==[{'role':'system','content':'本轮要求'}]
    assert client.get('/v1/responses/'+body['id']).json==body
    assert client.delete('/v1/responses/'+body['id']).json['deleted'] is True
    assert client.get('/v1/responses/'+body['id']).status_code==404


TOOL={'type':'function','name':'read','parameters':{'type':'object','properties':{'file_path':{'type':'string'}},'required':['file_path'],'additionalProperties':False},'strict':True}


@pytest.mark.parametrize('continuation', ['previous', 'replay'])
def test_function_result_history_and_instruction_replacement(monkeypatch, continuation):
    posted=[]
    def post(*a,**k):
        body=k['json'];posted.append(body)
        if len(posted)==1: return Reply('{"name":"read","arguments":{"file_path":"C:/vault/entry.md"}}')
        assert 'FILE_MARKER_538114' in body['chatInfo']
        assert 'old-instruction' not in json.dumps(body)
        assert 'new-instruction' in json.dumps(body)
        assert 'tools' not in body
        return Reply('已读取 FILE_MARKER_538114')
    monkeypatch.setattr(genai.requests,'post',post)
    client=create_app(Config(Token(),request_interval=0)).test_client()
    first=client.post('/v1/responses',json={'model':MODEL,'input':'Read a file','instructions':'old-instruction','tools':[TOOL]}).json
    call=next(i for i in first['output'] if i['type']=='function_call')
    output={'type':'function_call_output','call_id':call['call_id'],'output':'FILE_MARKER_538114'}
    body={'model':MODEL,'input':[output],'instructions':'new-instruction','tools':[TOOL]}
    if continuation=='previous': body['previous_response_id']=first['id']
    else: body['input']=[{'role':'user','content':'Read a file'}]+first['output']+[output]
    final=client.post('/v1/responses',json=body)
    assert final.status_code==200 and text_of(final.json)=='已读取 FILE_MARKER_538114'
    assert len(posted)==2


@pytest.mark.parametrize('failure', ['native','schema','parallel','truncated','required'])
def test_invalid_or_interrupted_action_batch_fails_without_executable_events(monkeypatch, failure):
    content='{"name":"read","arguments":{"file_path":"one"}}'
    if failure=='native': content='<|open|>tools<|sep|>unfinished'
    if failure=='schema': content='{"name":"read","arguments":{"file_path":42}}'
    if failure=='parallel': content+='\n'+content
    if failure=='required': content='I will read the file later.'
    class Truncated(Reply):
        def iter_lines(self,**kwargs):
            yield ('data: '+json.dumps({'choices':[{'delta':{'content':self.content},'finish_reason':'length'}]})).encode()
    posts=[]
    monkeypatch.setattr(genai.requests,'post',lambda *a,**k:posts.append(k['json']) or (Truncated(content) if failure=='truncated' else Reply(content)))
    client=create_app(Config(Token(),request_interval=0)).test_client()
    result=client.post('/v1/responses',json={'model':MODEL,'input':'Read','tools':[TOOL],'stream':True,'parallel_tool_calls':False,'tool_choice':'required'})
    data=events(result)
    assert data[-1]['type']=='response.failed'
    assert not any(e['type']=='response.completed' or e.get('item',{}).get('type')=='function_call' for e in data)
    assert len(posts)==1, 'Never inject a supplemental question'
    assert client.get('/v1/responses/'+data[-1]['response']['id']).status_code==404


@pytest.mark.parametrize('changes', [
    {'input':[{'role':'user','content':[{'type':'input_image','image_url':'http://example.test/a'}]}]},
    {'input':[{'type':'function_call_output','call_id':'missing','output':'data'}]},
    {'tools':[{'type':'web_search'}]}, {'background':True}, {'include':['output_text.logprobs']},
    {'input':[{'type':'reasoning','encrypted_content':'foreign_ciphertext'},{'role':'user','content':'hi'}]},
    {'text':{'format':{'type':'json_schema'}}}, {'input':[]}, {'stream':'true'}, {'max_output_tokens':0},
    {'tools':[{'type':'function','name':'read','parameters':{'$ref':'https://example.test/schema'}}]},
])
def test_unsupported_input_is_rejected_before_generation(monkeypatch, changes):
    monkeypatch.setattr(genai.requests,'post',lambda *a,**k:pytest.fail('Must reject before generation'))
    client=create_app(Config(Token())).test_client()
    assert client.post('/v1/responses',json={'model':MODEL,'input':'hi',**changes}).status_code==400


def test_store_false_missing_previous_auth_and_process_isolation(monkeypatch):
    monkeypatch.setattr(genai.requests,'post',lambda *a,**k:Reply('OK'))
    client=create_app(Config(Token(),api_key='test',request_interval=0)).test_client()
    assert client.post('/v1/responses',json={'model':MODEL,'input':'hi'}).status_code==401
    headers={'Authorization':'Bearer test'}
    body=client.post('/v1/responses',headers=headers,json={'model':MODEL,'input':'hi','store':False}).json
    assert client.get('/v1/responses/'+body['id'],headers=headers).status_code==404
    assert client.post('/v1/responses',headers=headers,json={'model':MODEL,'input':'hi','previous_response_id':body['id']}).status_code==404
    stored=client.post('/v1/responses',headers=headers,json={'model':MODEL,'input':'hi'}).json
    other=create_app(Config(Token(),request_interval=0)).test_client()
    assert other.get('/v1/responses/'+stored['id']).status_code==404


def test_response_cache_is_bounded_and_expires():
    cache=ResponseStore(capacity=1)
    cache.put({'id':'one'},[{'role':'user','content':'one'}])
    cache.put({'id':'two'},[])
    with pytest.raises(KeyError): cache.get('one')
    cache.ttl=0
    with pytest.raises(KeyError): cache.get('two')
    with pytest.raises(ValueError): ResponseStore(max_bytes=1).put({'id':'large'},[])


def test_dsh_optional_encrypted_field_stays_null_and_plaintext_replay_works(monkeypatch):
    posted=[]
    monkeypatch.setattr(genai.requests,'post',lambda *a,**k:posted.append(k['json']) or Reply('DSH compatible'))
    client=create_app(Config(Token(),request_interval=0)).test_client()
    body={'model':MODEL,'input':'hello','store':False,'reasoning':{'effort':'high','summary':'auto'},'include':['reasoning.encrypted_content']}
    first=client.post('/v1/responses',json=body)
    assert first.status_code==200
    thinking=next(item for item in first.json['output'] if item['type']=='reasoning')
    assert thinking['encrypted_content'] is None and thinking['summary'][0]['text']=='upstream explanation'
    replay={**body,'input':[{'role':'user','content':'hello'}]+first.json['output']+[{'role':'user','content':'continue the actual conversation'}]}
    second=client.post('/v1/responses',json=replay)
    assert second.status_code==200 and len(posted)==2
    assert 'upstream explanation' not in json.dumps(posted[1]), 'Reasoning must not become a new user instruction'


def test_stream_delivers_text_before_upstream_completion(monkeypatch):
    release=threading.Event()
    class GatedReply(Reply):
        def iter_lines(self,**kwargs):
            yield b'data: {"choices":[{"delta":{"content":"FIRST"},"finish_reason":null}]}'
            assert release.wait(3)
            yield b'data: {"choices":[{"delta":{"content":"LAST"},"finish_reason":"stop"}]}'
    monkeypatch.setattr(genai.requests,'post',lambda *a,**k:GatedReply(''))
    client=create_app(Config(Token(),request_interval=0)).test_client()
    response=client.post('/v1/responses',json={'model':MODEL,'input':'hello','stream':True},buffered=False)
    chunks=[]
    try:
        for chunk in response.response:
            chunks.append(chunk)
            if b'response.output_text.delta' in chunk and not release.is_set():
                assert b'FIRST' in chunk and not release.is_set()
                release.set()
        assert any(b'response.completed' in c for c in chunks)
    finally:
        release.set();response.close()


def test_completed_response_validates_against_official_sdk_schema(monkeypatch):
    sdk=pytest.importorskip('openai')
    monkeypatch.setattr(genai.requests,'post',lambda *a,**k:Reply('schema valid'))
    client=create_app(Config(Token(),request_interval=0)).test_client()
    body=client.post('/v1/responses',json={'model':MODEL,'input':'hello'}).json
    parsed=sdk.types.responses.Response.model_validate(body)
    assert parsed.output_text=='schema valid'


@pytest.mark.skipif(os.name!='nt',reason='Exercises an actual PowerShell command')
@pytest.mark.parametrize('stream', [False, True])
def test_official_sdk_stream_and_tool_result_with_an_actual_command(tmp_path,monkeypatch,stream):
    sdk=pytest.importorskip('openai')
    note=tmp_path/'note.md';note.write_text('UNSEEN_NOTE_743819',encoding='utf-8')
    command='Get-Content -LiteralPath "'+str(note)+'"'
    posted=[]
    def post(*a,**k):
        posted.append(k['json'])
        if len(posted)==1: return Reply(json.dumps({'name':'pwsh','arguments':{'command':command}}))
        assert 'UNSEEN_NOTE_743819' in k['json']['chatInfo']
        return Reply('总结：UNSEEN_NOTE_743819')
    monkeypatch.setattr(genai.requests,'post',post)
    app=create_app(Config(Token(),api_key='test',request_interval=0))
    server=make_server('127.0.0.1',0,app,threaded=True)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    tool={'type':'function','name':'pwsh','parameters':{'type':'object','properties':{'command':{'type':'string'}},'required':['command'],'additionalProperties':False},'strict':True}
    try:
        with sdk.OpenAI(base_url=f'http://127.0.0.1:{server.server_port}/v1',api_key='test',max_retries=0) as client:
            def generate(**kwargs):
                if stream:
                    with client.responses.stream(**kwargs) as output:
                        list(output)
                        return output.get_final_response()
                return client.responses.create(**kwargs)
            first=generate(model=MODEL,input='读取本机笔记并总结',tools=[tool])
            call=next(item for item in first.output if item.type=='function_call')
            args=json.loads(call.arguments)
            assert args['command']==command
            actual=subprocess.run(['pwsh','-NoLogo','-NoProfile','-Command',args['command']],capture_output=True,text=True,check=True).stdout.strip()
            final=generate(model=MODEL,previous_response_id=first.id,input=[{'type':'function_call_output','call_id':call.call_id,'output':actual}],tools=[tool])
            assert final.status=='completed' and final.output_text=='总结：UNSEEN_NOTE_743819'
            assert client.responses.retrieve(final.id).output_text==final.output_text
            client.responses.delete(final.id)
            with pytest.raises(sdk.NotFoundError):
                client.responses.retrieve(final.id)
        assert len(posted)==2 and note.read_text(encoding='utf-8')=='UNSEEN_NOTE_743819'
    finally:
        server.shutdown();server.server_close()

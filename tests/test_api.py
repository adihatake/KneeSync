import math
import os
os.environ['STORAGE_MODE']='memory'
from fastapi.testclient import TestClient
from main import app

client=TestClient(app)
DEVICE='ESP32-KNEE-01'
PROFILE='test-wearer'

def post(path, body=None):
    r=client.post(path,json=body or {})
    assert r.status_code==200,(path,r.status_code,r.text)
    return r.json()

def get(path):
    r=client.get(path)
    assert r.status_code==200,(path,r.status_code,r.text)
    return r.json()

def data(label, seconds=10):
    # Deliberately separable synthetic motion; not human validation.
    amplitude,gyro={'standing':(.02,.1),'walking':(1.5,30),'stairs_up':(4,100),'stairs_down':(6,150)}[label]
    return [dict(t_ms=i*20,ax=amplitude*math.sin(2*math.pi*i/50),ay=0.,az=9.81+amplitude*math.cos(2*math.pi*i/50),gx=gyro*math.sin(2*math.pi*i/50),gy=0.,gz=0.) for i in range(seconds*50)]

def record(label, mode='calibration', legacy=False):
    payload=dict(device=DEVICE,label=label if mode=='calibration' else 'other',duration_s=10)
    if not legacy: payload.update(mode=mode,profile=PROFILE)
    trial=post('/api/trials',payload);tid=trial['id']
    assert client.get('/api/device/command.txt',params={'device':DEVICE}).text==f'RECORD {tid} 10\n'
    post(f'/api/trials/{tid}/begin',{'device':DEVICE})
    rows=data(label)
    for n in range(10):
        post(f'/api/trials/{tid}/chunks',dict(device=DEVICE,chunk_index=n,samples=rows[n*50:(n+1)*50]))
        if mode=='monitor' and n==2:
            live=get(f'/api/trials/{tid}/samples')['recognition']
            assert live['activity']==('stairs' if label.startswith('stairs') else label)
            assert live['covered_s']==3 and sum(live['durations'].values())==3
    post(f'/api/trials/{tid}/complete',dict(device=DEVICE,sample_count=500))
    assert client.get('/api/device/command.txt',params={'device':DEVICE}).text=='IDLE\n'
    return tid,rows

def test_pipeline():
    assert client.get('/dashboard').status_code==200
    assert client.get('/activity').text==client.get('/dashboard').text
    assert client.post('/api/trials',json=dict(device=DEVICE,profile=PROFILE,mode='monitor',label='other')).status_code==409
    for label in ('standing','walking','stairs_up','stairs_down'):
        for n in range(3):record(label,legacy=(n==0))
    endpoint=f'/api/activity/{DEVICE}/{PROFILE}'
    assert client.post(endpoint+'/train').status_code==409
    m=post(endpoint+'/train?include_legacy=true')
    assert set(m['counts'].values())=={3}
    assert get(endpoint+'/model')['model']==m
    assert get('/api/activity/summaries')['summaries']==[]
    ids=[]
    for label in ('standing','walking','stairs_up','stairs_down'):
        tid,rows=record(label,'monitor');ids.append(tid)
        d=get(f'/api/trials/{tid}/samples');r=d['recognition']
        expected='stairs' if label.startswith('stairs') else label
        assert r['activity']==expected and len(r['timeline'])==10
        assert r['durations'][expected]==9 and r['durations']['unknown']==1
        assert sum(r['durations'].values())==10
        assert get(f'/api/activity/trial/{tid}/latest')['activity']==expected
        assert len(client.get(f'/api/trials/{tid}/csv').text.splitlines())==501
        post(f'/api/trials/{tid}/chunks',dict(device=DEVICE,chunk_index=0,samples=rows[:50]))
        post(f'/api/trials/{tid}/complete',dict(device=DEVICE,sample_count=500))
        rows[0]['ax']=999
        assert client.post(f'/api/trials/{tid}/chunks',json=dict(device=DEVICE,chunk_index=0,samples=rows[:50])).status_code==409
    saved=get('/api/activity/summaries')['summaries']
    assert len(saved)==4 and {r['id'] for r in saved}==set(ids)
    assert sum(r['duration_s'] for r in saved)==40
    assert get('/api/summaries')['summaries']==[]
    assert len(get('/api/trials')['trials'])==16


def test_timeout_and_recovery(monkeypatch):
    import main
    from datetime import datetime, timezone, timedelta
    clock=[datetime(2026,11,30,tzinfo=timezone.utc)]
    monkeypatch.setattr(main,'utcnow',lambda:clock[0])
    device='timeout-device'
    def advance(s):clock[0]+=timedelta(seconds=s)
    def start():return post('/api/trials',dict(device=device,label='standing',duration_s=4))['id']
    def begin(tid):return post(f'/api/trials/{tid}/begin',dict(device=device))
    def chunk(tid,index=0):return client.post(f'/api/trials/{tid}/chunks',json=dict(device=device,chunk_index=index,samples=data('standing',4)[index*50:(index+1)*50]))
    def status(tid):return get(f'/api/trials/{tid}')
    def idle():return client.get('/api/device/command.txt',params={'device':device}).text=='IDLE\n'
    a=start();advance(2.99);assert status(a)['status']=='queued'
    advance(.01);main.sweep_due_trials();assert main.trials_mem[a]['status']=='failed'
    assert status(a)['failure_reason']=='command_timeout' and idle()
    assert client.post(f'/api/trials/{a}/begin',json={'device':device}).status_code==410
    b=start();begin(b);advance(3);assert status(b)['failure_reason']=='first_chunk_timeout' and idle()
    c=start();begin(c);advance(2);assert chunk(c).status_code==200
    advance(2);assert chunk(c,1).status_code==200
    advance(3);assert status(c)['failure_reason']=='upload_timeout' and idle()
    assert len(get(f'/api/trials/{c}/samples')['samples'])==100
    d=start();assert chunk(c,2).status_code==410
    assert client.get('/api/device/command.txt',params={'device':device}).text==f'RECORD {d} 4\n'
    begin(d)
    for i in range(4):
        advance(1);assert chunk(d,i).status_code==200
    post(f'/api/trials/{d}/complete',dict(device=device,sample_count=200));advance(5)
    assert status(d)['status']=='completed' and idle()
    e=start();begin(e);post(f'/api/trials/{e}/fail',dict(device=device,reason='imu_read_error'))
    assert status(e)['status']=='failed' and idle()
    f=start();begin(f);post(f'/api/trials/{f}/cancel');assert chunk(f).status_code==410 and idle()


def test_watchdog_without_polling():
    import main,time
    device='watchdog-device'
    with TestClient(app) as c:
        tid=c.post('/api/trials',json=dict(device=device,label='standing',duration_s=4)).json()['id']
        deadline=time.monotonic()+4.5
        while time.monotonic()<deadline and main.trials_mem[tid]['status']!='failed':time.sleep(.05)
        assert main.trials_mem[tid]['failure_reason']=='command_timeout'
        assert main.controls_mem[device]['action']=='idle'

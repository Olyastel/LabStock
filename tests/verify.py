import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

root = Path(__file__).resolve().parents[1]
port = int(os.getenv('LABSTOCK_TEST_PORT', '8088'))
folder = root / 'verification' / 'integration'
evidence = root / 'test-results'
evidence.mkdir(parents=True, exist_ok=True)
checks = []
commands = []
base = f'http://127.0.0.1:{port}/api'
compose = ['docker', 'compose', '-p', os.getenv('LABSTOCK_TEST_PROJECT', 'labstock-package-check')]

def run(args):
    p = subprocess.run(args, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(p.stdout, flush=True)
    commands.append({'command':args, 'status':p.returncode, 'output':p.stdout})
    if p.returncode:
        raise RuntimeError('Команда Docker завершилась с ошибкой')
    return p.stdout

def api(path, payload=None, method=None):
    req = Request(base + path, data=None if payload is None else json.dumps(payload).encode(),
                  headers={'Content-Type':'application/json'}, method=method)
    try:
        with urlopen(req, timeout=15) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)

def get(path):
    status, data = api(path)
    if status != 200:
        raise RuntimeError(f'{path}: HTTP {status}: {data}')
    return data

def check(name, passed, actual):
    checks.append({'name':name, 'passed':bool(passed), 'actual':actual})
    print(('ПРОЙДЕНО: ' if passed else 'ОШИБКА: ') + name, flush=True)
    if not passed:
        raise RuntimeError(name)

def snapshot():
    return {'items':get('/items'), 'operations':get('/operations')}

def movement(item_id, kind, quantity, basis='Проверка движения запасов', **extra):
    return api('/operations', {'item_id':item_id,'kind':kind,'quantity':quantity,'basis':basis, **extra})

def report(item_id, start, end):
    return get('/report?' + urlencode({'item_id':item_id,'start':str(start),'end':str(end)}))

result = {'environment':'Отдельный проект и новый именованный том на том же компьютере',
          'limitation':'Другая машина / чистая ОС не использовалась', 'port':port}
try:
    if folder.exists():
        raise RuntimeError('Папка integration уже существует. Сохраните результаты и переместите папку перед повторным запуском.')
    folder.mkdir(parents=True)
    for sub, names in {
        'app':['Dockerfile','requirements.txt','main.py'],
        'nginx':['Dockerfile','default.conf.template','index.html'],
    }.items():
        (folder/sub).mkdir()
        for name in names:
            shutil.copy2(root/sub/name, folder/sub/name)
    shutil.copy2(root/'compose.yaml',folder/'compose.yaml')
    shutil.copy2(root/'.env.example',folder/'.env.example')
    config = (root/'.env.example').read_text()
    config = '\n'.join(f'WEB_PORT={port}' if line.startswith('WEB_PORT=') else line for line in config.splitlines())+'\n'
    (folder/'.env').write_text(config)
    run(compose + ['config','--quiet'])
    run(compose + ['build','--no-cache'])
    run(compose + ['up','-d','--wait','--wait-timeout','120'])
    empty = snapshot()
    check('Чистое хранилище',empty == {'items':[],'operations':[]},empty)
    status,a = api('/items',{'name':'Контрольные перчатки','unit':'уп.','minimum':5})
    check('Создание первой карточки',status == 201 and a['quantity']==0 and a['deficit']==5,a)
    status,b = api('/items',{'name':'Контрольная жидкость','unit':'мл','minimum':0})
    check('Вторая единица измерения',status == 201 and b['id']!=a['id'] and b['quantity']==0,b)
    aid,bid=a['id'],b['id']
    for query in ['перчатки',str(aid)]:
        found=get('/items?'+urlencode({'q':query}))
        check('Поиск: '+query,len(found)==1 and found[0]['id']==aid,found)
    for kind,qty in [('receipt',12),('issue',8)]:
        status,data=movement(aid,kind,qty)
        check(f'{kind}: {qty}',status==201,data)
    state=snapshot()
    check('Остаток 4 и дефицит 1',state['items'][0]['quantity']==4 and state['items'][0]['deficit']==1,state)
    for qty,expected in [(5,409),(0,422),(-1,422),('abc',422),('0.5',422)]:
        status,data=movement(aid,'issue',qty)
        check('Отклонение количества '+str(qty),status==expected and snapshot()==state,{'status':status,'response':data})
    for payload in [
        {'item_id':999999,'kind':'receipt','quantity':1,'basis':'Проверка'},
        {'item_id':aid,'kind':'receipt','quantity':1,'basis':'   '},
    ]:
        status,data=api('/operations',payload)
        expected=404 if payload['item_id']==999999 else 422
        check('Отказ: отсутствующая позиция или пустое основание',status==expected and snapshot()==state,{'status':status,'response':data})
    status,data=movement(aid,'receipt',1)
    check('Пополнение до минимума',status==201 and data['item']['quantity']==5 and not data['item']['low_stock'],data)
    operations=get('/operations?item_id='+str(aid))
    dates=[datetime.fromisoformat(op['timestamp']).astimezone(ZoneInfo('Europe/Moscow')).date() for op in operations]
    start,end=min(dates),max(dates)
    r=report(aid,start,end)
    check('Отчёт 0 + 13 - 8 = 5',
          [r[k] for k in ['opening','receipts','issues','closing']]==[0,13,8,5] and len(r['operations'])==3,r)
    (evidence/'final-check-example-report.json').write_text(json.dumps(r,ensure_ascii=False,indent=2))
    earlier=report(aid,start-timedelta(days=1),start-timedelta(days=1))
    later=report(aid,end+timedelta(days=1),end+timedelta(days=1))
    check('Период до операций',earlier['closing']==0 and not earlier['operations'],earlier)
    check('Начальный остаток периода после операций',later['opening']==5 and later['closing']==5 and not later['operations'],later)
    status,data=api('/report?'+urlencode({'item_id':aid,'start':str(end+timedelta(days=1)),'end':str(start)}))
    check('Отказ при обратном периоде',status==422,{'status':status,'response':data})
    barrier=Barrier(2)
    def issue(n):
        barrier.wait(timeout=10)
        return movement(aid,'issue',4,basis=f'Параллельная выдача {n}')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(issue,[1,2]))
    state=snapshot()
    check('Одновременные выдачи',sorted(r[0] for r in results)==[201,409] and state['items'][0]['quantity']==1 and len(state['operations'])==4,results)
    for minimum,low in [(1,False),(2,True)]:
        status,data=api(f'/items/{aid}/minimum',{'minimum':minimum},'PATCH')
        check('Изменение минимума '+str(minimum),status==200 and data['quantity']==1 and data['low_stock']==low,data)
    before=snapshot()
    status,data=api(f'/items/{aid}/minimum',{'minimum':-1},'PATCH')
    check('Отрицательный минимум отклонён',status==422 and snapshot()==before,{'status':status,'response':data})
    status,data=movement(bid,'receipt','0.125')
    check('Дробное поступление 0.125 мл',status==201 and data['item']['quantity']==0.125,data)
    status,data=movement(bid,'issue','0.025')
    check('Точный остаток 0.100 мл',status==201 and data['item']['quantity']==0.1,data)
    before=snapshot()
    status,data=movement(bid,'receipt','0.0001')
    check('Лишняя точность отклонена',status==422 and snapshot()==before,{'status':status,'response':data})
    run(compose+['up','-d','--force-recreate','--wait','--wait-timeout','120'])
    after=snapshot()
    check('Сохранность после пересоздания',before==after,after)
    run(compose+['ps'])
    result['passed']=True
    result['final_state']=after
    print('\nИТОГ: ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ. Проверка выполнялась в отдельном проекте Compose.')
except Exception as error:
    result['passed']=False
    result['error']=str(error)
    print('\nПРОВЕРКА ОСТАНОВЛЕНА:',error)
    print('Подробности доступны в протоколе проверки.')
finally:
    result['checks']=checks
    result['commands']=commands
    (evidence/'final-acceptance.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print('Протокол: test-results/final-acceptance.json')
if not result.get('passed'):
    sys.exit(1)

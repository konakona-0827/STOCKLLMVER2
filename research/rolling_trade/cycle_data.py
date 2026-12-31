"""Fixed historical universe and raw data for the walk-forward replay."""
from pathlib import Path
import json
import hashlib
import time

CACHE = Path(__file__).resolve().parents[2]/'local_data/cycle'
OUT = CACHE.parents[1]/'reports/cycle_20261218'
TYPES = ('TaiwanStockPrice','TaiwanStockInstitutionalInvestorsBuySell','TaiwanStockMonthRevenue')


def universe(fetch=False):
    CACHE.mkdir(exist_ok=True,parents=True)
    if fetch:
        import requests
        session=requests.Session()
    manifest = OUT/'sources.json'
    known = json.loads(manifest.read_bytes()) if manifest.exists() else {}
    hashes = {}
    def get(name, url, params):
        path = CACHE/(name+'.json')
        if not path.exists() and fetch:
            time.sleep(.25)
            response=session.get(url,params=params,timeout=25)
            response.raise_for_status()
            raw=response.content
            obj=response.json()
            if obj.get('stat')!='OK' and obj.get('status')!=200:
                raise ValueError(name+str(obj.get('msg')))
            if known and hashlib.sha256(raw).hexdigest()!=known[name]:
                raise ValueError('Source revision '+name)
            path.write_bytes(raw)
        data=path.read_bytes()
        hashes[name]=hashlib.sha256(data).hexdigest()
        return json.loads(data)
    members={}
    for i in range(1,32):
        if i in (7,13,19):continue
        code=f'{i:02}'
        d=get('sector'+code,'https://www.twse.com.tw/exchangeReport/MI_INDEX',
              dict(response='json',date='20210104',type=code))
        if d['date']!='20210104' or d['type']!=code:raise ValueError(code)
        rows=d['tables'][8]['data']
        liquid=sorted(((int(r[4].replace(',','')),r[0]) for r in rows if r[0].isdigit()
                       and len(r[0])==4 and r[4].replace(',','').isdigit()),reverse=True)
        for _, s in liquid[:4]:
            if s in members:raise ValueError(s)
            members[s]=code
    for s in ['TAIEX',*members]:
        for i,ds in enumerate(TYPES):
            if s=='TAIEX' and i:continue
            get(f'{s}_{i}','https://api.finmindtrade.com/api/v4/data',
                dict(dataset=ds,data_id=s,start_date='2021-01-01',end_date='2026-12-18'))
    if known and hashes!=known:raise ValueError('Data changed')
    return members, hashes


if __name__=='__main__':
    print(len(universe(True)[0]))

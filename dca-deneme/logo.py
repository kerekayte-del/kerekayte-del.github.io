import json,subprocess,os,time,concurrent.futures as cf
M=json.load(open('alan.json')); os.makedirs('logo',exist_ok=True)
def g(x):
    t,d=x; f=f'logo/{t}__{d}'
    r=subprocess.run(['curl','-s','-L','-m','20','-o',f,'-w','%{http_code} %{content_type} %{size_download}','https://cdn.tickerlogos.com/'+d],capture_output=True,text=True).stdout.split(' ')
    if r[0]!='200' or not r[1].startswith('image'):
        if os.path.exists(f): os.remove(f)
    time.sleep(1); return t,d,' '.join(r)
with cf.ThreadPoolExecutor(6) as ex:
    R=list(ex.map(g,[(t,d) for t in M for d in M[t]]))
open('sonuc.txt','w').write('\n'.join('|'.join(x) for x in R))

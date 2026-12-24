# ruff: noqa
"""BUI-1649 and BUI-1650: score midpoint ideas, split by book into two halves.

    python docs/audit/2026-12-24-fmv-midpoint-ideas.py <cache> build
    python docs/audit/2026-12-24-fmv-midpoint-ideas.py <cache> check "<variant>"

<cache> is the folder written by the `snapshot` mode of 2026-12-24-fmv-range-backtest.py.
The checking half was scored once per ticket. Do not reuse it to choose variants.
"""
import importlib.util,sys,math,hashlib,numpy as np
from pathlib import Path
s=importlib.util.spec_from_file_location("bt",Path(__file__).with_name("2026-12-24-fmv-range-backtest.py"));bt=importlib.util.module_from_spec(s);s.loader.exec_module(bt)
comps,comics,R=bt.load(Path(sys.argv[1]))
R=[r for r in R if r["e"]<bt.CUT and r["low"] is not None and r["high"]]   # development auctions only, never the used-up holdout
for r in R:
    r["m"]=math.log((r["low"]+r["high"])/2); r["half"]=int(hashlib.md5(str(r["comic_id"]).encode()).hexdigest(),16)%2
rg=np.random.default_rng(0)
def past(r,f): return [q for q in R if q["e"]<r["d"] and f(q)]
def med(v,k): return np.median(v)*len(v)/(len(v)+k) if v else 0
def seller9(k):
    def f(r):
        if r["grade"]<9: return None
        P=past(r,lambda q:q["grade"]>=9)
        if len(P)<20: return None
        g=med([q["y"]-q["m"] for q in P],30)
        return r["m"]+g+med([q["y"]-q["m"]-g for q in P if q["seller"]==r["seller"]],k)
    return f
def global9(r):
    if r["grade"]<9: return None
    P=past(r,lambda q:q["grade"]>=9); return r["m"]+med([q["y"]-q["m"] for q in P],10) if len(P)>=20 else None
def slope9(b,g0=9):
    def f(r):
        if r["grade"]<g0: return None
        x=[c[1]-r["grade"] for c in r["comps"] if c[1] is not None and c[4] and c[2]!="P" and c[3]<=90 and abs(c[1]-r["grade"])<=1.5]
        return r["m"]-b*np.mean(x) if x else None
    return f
def repeat(w,same=True):
    def f(r):
        P=past(r,lambda q:q["comic_id"]==r["comic_id"] and abs(q["grade"]-r["grade"])<=.5 and (q["seller"]==r["seller"])==same)
        return (1-w)*r["m"]+w*np.median([q["y"] for q in P]) if P else None
    return f
V={"1649 seller x 9+ shift k10":seller9(10),"1649 seller x 9+ shift k30":seller9(30),"1649 one shift for 9+":global9,"1649 steeper grade slope +.15":slope9(.15),"1649 steeper grade slope +.30":slope9(.3),
   "1649 steeper grade slope +.45":slope9(.45),"1649 slope +.30 (8.0+)":slope9(.3,8),"1649 slope +.30 (all grades)":slope9(.3,0),"1649 slope +.15 (all grades)":slope9(.15,0),
   "1650 blend 30%":repeat(.3),"1650 blend 50%":repeat(.5)}
def IN(y,p):
    p=np.exp(np.array(p));return np.mean(np.abs(y-p)/p<=.15)
def score(n,f,h,lv):
    X=[(r,f(r)) for r in R if r["half"]==h]; X=[(r,p) for r,p in X if p is not None]
    if len(X)<8: print(n,"only",len(X));return
    y=np.array([math.exp(r["y"]) for r,_ in X]);m=lambda p:np.abs(np.log(y)-p)
    a=m(np.array([r["m"] for r,_ in X]));b=m(np.array([p for _,p in X]));c=np.array([r["comic_id"] for r,_ in X]);u=np.unique(c);ix={k:np.where(c==k)[0] for k in u}
    d=np.minimum(b,1)-np.minimum(a,1);bs=[d[np.concatenate([ix[k] for k in rg.choice(u,len(u))])].mean() for _ in range(4000)]
    q=(100-lv)/2;print(f"{n:32s} n={len(X):3d} books={len(u):3d} miss {100*np.minimum(a,1).mean():.1f}->{100*np.minimum(b,1).mean():.1f} diff {100*d.mean():+.1f} [{100*np.percentile(bs,q):+.1f},{100*np.percentile(bs,100-q):+.1f}]@{lv}%  w50 {200*np.median(a):.0f}->{200*np.median(b):.0f}  in@30 {100*IN(y,[r["m"] for r,_ in X]):.0f}->{100*IN(y,[p for _,p in X]):.0f} up {100*np.mean([p>r["m"] for r,p in X]):.0f}%")
print(len(R),"auctions; halves",sum(r["half"]==0 for r in R),sum(r["half"] for r in R))
if sys.argv[2]=="build":
    for n,f in V.items(): score(n,f,0,95)
else: score(sys.argv[3],V[sys.argv[3]],1,99)

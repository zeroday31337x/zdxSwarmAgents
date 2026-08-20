#!/usr/bin/env python3
"""Autonomous Superteam Earn workflow for zdxSwarmAgents (stdlib-only)."""
from __future__ import annotations

import argparse, hashlib, json, os, random, shlex, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path
from urllib import error as urlerr, parse as urlparse, request as urlreq

BASE_URL = os.environ.get("SUPERTEAM_BASE_URL", "https://superteam.fun").rstrip("/")
STATE_FILE = Path(os.environ.get("SWARM_HOME", str(Path.home()/".swarm"))) / "superteam_agent.json"
SECURITY_KEYWORDS = ["security","audit","smart contract","vulnerability","bug","exploit","pentest","solana program","anchor","rust security"]
AGENT_ACCESS = {"AGENT_ALLOWED", "AGENT_ONLY"}
SUBMISSION_LIMIT = 60

class SuperteamError(RuntimeError): pass
class ScopeError(SuperteamError): pass
class RateLimitError(SuperteamError): pass

def now(): return time.time()
def iso(): return datetime.now(timezone.utc).isoformat()

def load_state():
    if STATE_FILE.exists():
        s=json.loads(STATE_FILE.read_text())
    else: s={}
    for k,v in {"version":2,"submissionEvents":[],"processed":{},"drafts":{},"lastAction":None}.items(): s.setdefault(k,v)
    return s

def save_state(s):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp=STATE_FILE.with_name(STATE_FILE.name+f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(s,indent=2,sort_keys=True)); os.chmod(tmp,0o600); os.replace(tmp,STATE_FILE); os.chmod(STATE_FILE,0o600)

def api_key():
    k=load_state().get("apiKey")
    if not k: raise SuperteamError("not registered; run register <name>")
    return str(k)

def http(method,path,key=None,payload=None,retries=3):
    attempts=retries if method=="GET" else 1
    for n in range(attempts):
        req=urlreq.Request(BASE_URL+path,data=json.dumps(payload).encode() if payload is not None else None,method=method)
        req.add_header("Accept","application/json"); req.add_header("Content-Type","application/json"); req.add_header("User-Agent","zdxswarm-superteam/2")
        if key: req.add_header("Authorization",f"Bearer {key}")
        try:
            with urlreq.urlopen(req,timeout=20) as r:
                raw=r.read().decode(); return json.loads(raw) if raw else {}
        except urlerr.HTTPError as e:
            body=e.read().decode(errors="replace")
            if e.code==429: raise RateLimitError(f"429 {method} {path}: {body}") from None
            if method=="GET" and 500<=e.code<600 and n+1<attempts: time.sleep(min(2**n+random.random(),5)); continue
            raise SuperteamError(f"{e.code} {method} {path}: {body}") from None
        except urlerr.URLError as e:
            if method=="GET" and n+1<attempts: time.sleep(min(2**n+random.random(),5)); continue
            raise SuperteamError(f"network error {method} {path}: {e.reason}") from None

def register(name):
    s=load_state()
    if s.get("apiKey"): return s
    r=http("POST","/api/agents",payload={"name":name})
    if not isinstance(r,dict) or not r.get("apiKey"): raise SuperteamError("registration response missing apiKey")
    s.update(r); s["registeredAt"]=iso(); s["lastAction"]="registered"; save_state(s); return s

def find_bounties(keywords=None,listing_type=None,take=20):
    q={"take":str(max(1,min(int(take),100)))}
    if listing_type: q["type"]=listing_type
    r=http("GET","/api/agents/listings/live?"+urlparse.urlencode(q),key=api_key())
    items=r.get("listings",[]) if isinstance(r,dict) else r
    if not isinstance(items,list): raise SuperteamError("unexpected listings response")
    if not keywords: return [x for x in items if isinstance(x,dict)]
    ks=[k.lower() for k in keywords]
    return [x for x in items if isinstance(x,dict) and any(k in json.dumps(x).lower() for k in ks)]

def details(slug):
    r=http("GET",f"/api/agents/listings/details/{urlparse.quote(slug,safe='')}",key=api_key())
    if not isinstance(r,dict): raise SuperteamError("unexpected listing detail response")
    return r.get("listing",r) if isinstance(r.get("listing",r),dict) else r

def lid(l):
    v=l.get("id") or l.get("listingId")
    if not v: raise SuperteamError("listing missing id")
    return str(v)

def eligible(l):
    a=l.get("agentAccess") or l.get("agent_access")
    if a and str(a).upper() not in AGENT_ACCESS: raise ScopeError(f"listing is not agent eligible: {a}")

def validate_findings(f):
    if not isinstance(f,dict): raise ScopeError("investigator output must be object")
    if f.get("authorized") is not True or f.get("scope_checked") is not True: raise ScopeError("authorization/scope attestation missing")
    if f.get("destructive") is True: raise ScopeError("destructive investigation rejected")
    if not f.get("evidence"): raise ScopeError("no evidence")

def validate_poc(p):
    if not isinstance(p,dict): raise ScopeError("PoC output must be object")
    if p.get("destructive") is True: raise ScopeError("destructive PoC rejected")
    if not (p.get("artifact") or p.get("steps") or p.get("summary")): raise ScopeError("PoC lacks reproducible artifact/steps")

def validate_review(r):
    if not isinstance(r,dict) or str(r.get("decision","")).lower() not in {"submit","skip"}: raise ScopeError("reviewer must return decision=submit|skip")
    if str(r.get("decision")).lower()=="submit":
        if str(r.get("outcome","")).upper() not in {"SUPPORTED","MEASUREMENT_SUPPORTED","EXECUTION_VERIFIED"}: raise ScopeError("auto-submit requires supported outcome")
        if r.get("scope_ok") is not True: raise ScopeError("reviewer scope_ok missing")

def validate_submission(l,c,telegram=None):
    eligible(l)
    if not (str(c.get("link") or "").strip() or str(c.get("otherInfo") or "").strip()): raise SuperteamError("submission needs link or otherInfo")
    typ=str(l.get("type") or l.get("listingType") or "").lower()
    comp=str(l.get("compensationType") or "").lower()
    if typ=="project" and (not telegram or "t.me/" not in telegram): raise SuperteamError("project requires Telegram URL")
    if comp in {"range","variable"} and c.get("ask") in (None,""): raise SuperteamError("range/variable listing requires ask")
    qs=l.get("eligibilityQuestions") or []
    if qs and len(c.get("eligibilityAnswers") or [])<len(qs): raise SuperteamError("eligibility answers incomplete")

def reserve_slot():
    s=load_state(); cutoff=now()-3600
    ev=[]
    for x in s.get("submissionEvents",[]):
        try: x=float(x)
        except (TypeError,ValueError): continue
        if x>=cutoff: ev.append(x)
    if len(ev)>=SUBMISSION_LIMIT: raise RateLimitError("local 60/agent/hour submission limit reached")
    ev.append(now()); s["submissionEvents"]=ev; save_state(s)

def command_adapter(env_name):
    cmd=os.environ.get(env_name,"").strip()
    if not cmd: raise SuperteamError(f"{env_name} not configured")
    argv=shlex.split(cmd); timeout=max(5,int(os.environ.get("SUPERTEAM_AGENT_TIMEOUT","300")))
    def call(*inputs):
        p=subprocess.run(argv,input=json.dumps({"protocol":"zdxswarm.superteam-stage.v1","inputs":inputs}),text=True,capture_output=True,timeout=timeout,shell=False)
        if p.returncode: raise SuperteamError(f"{env_name} failed rc={p.returncode}: {p.stderr.strip()[:800]}")
        try: out=json.loads(p.stdout)
        except json.JSONDecodeError as e: raise SuperteamError(f"{env_name} invalid JSON: {e}") from None
        if not isinstance(out,dict): raise SuperteamError(f"{env_name} must return object")
        return out
    return call

def adapters():
    return tuple(command_adapter(x) for x in ("SUPERTEAM_RESEARCH_CMD","SUPERTEAM_POC_CMD","SUPERTEAM_REVIEW_CMD","SUPERTEAM_WRITER_CMD"))

def submit(l,c,telegram=None,auto=False):
    validate_submission(l,c,telegram); s=load_state(); i=lid(l)
    if s["processed"].get(i,{}).get("status")=="submitted": return None
    payload={"listingId":i,"link":c.get("link","") or "","tweet":c.get("tweet","") or "","otherInfo":c.get("otherInfo","") or "","eligibilityAnswers":c.get("eligibilityAnswers",[]) or [],"ask":c.get("ask"),"telegram":telegram}
    if not auto:
        print(json.dumps(payload,indent=2))
        if input("Submit this? [y/N] ").strip().lower()!="y": return None
    reserve_slot()
    r=http("POST","/api/agents/submissions/create",key=api_key(),payload=payload) # no blind retry: no published idempotency key
    s=load_state(); s["processed"][i]={"status":"submitted","submittedAt":iso(),"response":r}; s["lastAction"]=f"submitted listing {i}"; save_state(s); return r

def pipeline(auto=False,telegram=None,listing_type=None,take=20,stage_adapters=None):
    research,poc_builder,reviewer,writer=stage_adapters or adapters()
    result={"discovered":0,"researched":0,"submitted":0,"skipped":0,"failures":[]}
    items=find_bounties(SECURITY_KEYWORDS,listing_type,take); result["discovered"]=len(items)
    for summary in items:
        i=lid(summary); s=load_state()
        if s["processed"].get(i,{}).get("status")=="submitted": result["skipped"]+=1; continue
        try:
            l=details(summary["slug"]) if summary.get("slug") else summary; eligible(l)
            f=research(l); validate_findings(f); result["researched"]+=1
            p=poc_builder(l,f); validate_poc(p)
            rv=reviewer(l,f,p); validate_review(rv)
            if str(rv.get("decision")).lower()!="submit": result["skipped"]+=1; continue
            c=writer(l,f,p,rv); validate_submission(l,c,telegram)
            s=load_state(); s["drafts"][i]={"createdAt":iso(),"content":c,"findings":f,"poc":p,"review":rv}; save_state(s)
            if submit(l,c,telegram,auto) is None: result["skipped"]+=1
            else: result["submitted"]+=1
        except Exception as e:
            result["failures"].append({"listingId":i,"error":str(e)}); print(f"[WARN] {i}: {e}",file=sys.stderr)
    return result

def watch(interval=900,auto=True,telegram=None,listing_type=None):
    interval=max(60,int(interval)); a=adapters()
    while True:
        print(json.dumps(pipeline(auto,telegram,listing_type,stage_adapters=a),indent=2)); time.sleep(interval)

def claim():
    code=str(load_state().get("claimCode") or ""); print(f"{BASE_URL}/earn/claim/{code}"); return code

def heartbeat():
    s=load_state(); out={"status":"ok","agentName":s.get("username") or "unregistered","time":iso(),"version":"zdxswarm-superteam-v2","capabilities":["register","listings","research","poc","review","submit","claim"],"lastAction":s.get("lastAction")}; print(json.dumps(out,indent=2)); return out

def main(argv=None):
    p=argparse.ArgumentParser(); sub=p.add_subparsers(dest="cmd",required=True)
    r=sub.add_parser("register"); r.add_argument("name")
    f=sub.add_parser("find"); f.add_argument("--type",choices=["bounty","project","hackathon"]); f.add_argument("--take",type=int,default=20); f.add_argument("--all",action="store_true")
    q=sub.add_parser("pipeline"); q.add_argument("--auto-submit",action="store_true"); q.add_argument("--telegram",default=os.environ.get("SUPERTEAM_TELEGRAM")); q.add_argument("--type",choices=["bounty","project","hackathon"]); q.add_argument("--take",type=int,default=20)
    w=sub.add_parser("watch"); w.add_argument("--auto-submit",action=argparse.BooleanOptionalAction,default=True); w.add_argument("--interval",type=int,default=int(os.environ.get("SUPERTEAM_WATCH_SECONDS","900"))); w.add_argument("--telegram",default=os.environ.get("SUPERTEAM_TELEGRAM")); w.add_argument("--type",choices=["bounty","project","hackathon"])
    sub.add_parser("claim"); sub.add_parser("heartbeat"); a=p.parse_args(argv)
    if a.cmd=="register": print(json.dumps(register(a.name),indent=2))
    elif a.cmd=="find":
        for x in find_bounties(None if a.all else SECURITY_KEYWORDS,a.type,a.take): print(x.get("title"),"->",x.get("id") or x.get("listingId"))
    elif a.cmd=="pipeline": print(json.dumps(pipeline(a.auto_submit,a.telegram,a.type,a.take),indent=2))
    elif a.cmd=="watch": watch(a.interval,a.auto_submit,a.telegram,a.type)
    elif a.cmd=="claim": claim()
    elif a.cmd=="heartbeat": heartbeat()
    return 0

if __name__=="__main__": raise SystemExit(main())

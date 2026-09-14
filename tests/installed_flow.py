"""Installed CLI journey; actual gateway, tools, Tailcat and a local model fixture."""
import concurrent.futures
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import yaml

repo,plugin,helper,region=sys.argv[1:]
root=Path(tempfile.mkdtemp(prefix="hermes-link-installed-"))
processes=[]
work=root/"worker-workspace";work.mkdir()
(work/"run_suite.py").write_text("from pathlib import Path\np=Path('executions')\nn=int(p.read_text()) if p.exists() else 0\np.write_text(str(n+1))\nprint('LINK-OK')\n")
class Provider(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def do_POST(self):
        q=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tools={t["function"]["name"] for t in q.get("tools",[])}
        messages=q.get("messages",[])
        last=messages[-1] if messages else {}
        with (root/"provider-calls.jsonl").open("a") as f:f.write(json.dumps({"tools":sorted(tools),"last_role":last.get("role"),"model":q.get("model")})+"\n")
        tool=None;args={}
        if last.get("role")!="tool":
            if "a2a_call" in tools and q.get("model")=="fixture-alice":
                tool="a2a_call";args={"agent":"spark","message":"Run the configured test suite once and summarize."}
            elif "terminal" in tools:
                tool="terminal";args={"command":"python3 run_suite.py"}
        message={"role":"assistant","content":"LINK-OK"}
        if tool:message={"role":"assistant","content":None,"tool_calls":[{"id":"fixture-call","type":"function","function":{"name":tool,"arguments":json.dumps(args)}}]}
        obj={"id":"fixture","object":"chat.completion","created":1,"model":"fixture","choices":[{"index":0,"message":message,"finish_reason":"tool_calls" if tool else "stop"}],"usage":{"prompt_tokens":10,"completion_tokens":10,"total_tokens":20}}
        self.send_response(200)
        if q.get("stream"):
            self.send_header("Content-Type","text/event-stream");self.end_headers()
            delta=dict(message);delta.pop("role",None)
            if tool:delta["tool_calls"][0]["index"]=0
            self.wfile.write(("data: "+json.dumps({"id":"fixture","choices":[{"index":0,"delta":delta,"finish_reason":None}]})+"\n\n").encode())
            self.wfile.write(("data: "+json.dumps({"id":"fixture","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls" if tool else "stop"}]})+"\n\ndata: [DONE]\n\n").encode())
        else:
            body=json.dumps(obj).encode();self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
provider=ThreadingHTTPServer(("127.0.0.1",0),Provider)
threading.Thread(target=provider.serve_forever,daemon=True).start()

def env(name):
    h=root/name
    return {"PATH":os.environ["PATH"],"HOME":str(root/"home"),"HERMES_HOME":str(h),"PYTHONPATH":repo,
        "PYTHONUNBUFFERED":"1","TS_DEBUG_ALWAYS_USE_DERP":"true","IN_TS_TEST":"true","HERMES_QUIET":"1"}

def cli(name,*args,input=None,ok=True,timeout=45):
    r=subprocess.run([sys.executable,"-m","hermes_cli.main",*args],env=env(name),cwd=root,input=input,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    if ok and r.returncode:raise AssertionError(f"CLI {' '.join(args)} failed: {r.stdout}\n{r.stderr}")
    return r

def result(r):
    # Ignore non-secret startup banner if the host CLI emits one.
    lines=r.stdout.splitlines()
    for line in reversed(lines):
        if line.startswith("{"):return json.loads(line)
    raise AssertionError("No JSON result: "+r.stdout+r.stderr)

def start(name):
    log=open(root/(name+"-gateway.log"),"a")
    p=subprocess.Popen([sys.executable,"-m","hermes_cli.main","gateway","run"],env=env(name),cwd=root,stdout=log,stderr=subprocess.STDOUT)
    processes.append(p)
    deadline=time.monotonic()+40
    while time.monotonic()<deadline:
        if p.poll() is not None:raise AssertionError("Gateway exited: "+(root/(name+"-gateway.log")).read_text()[-12000:])
        if (root/name/"plugin-data/tailcat-link/runtime.json").exists():return p
        time.sleep(.1)
    raise AssertionError("Gateway not ready: "+(root/(name+"-gateway.log")).read_text()[-12000:])

def stop(p):
    p.send_signal(signal.SIGTERM)
    try:p.wait(timeout=15)
    except subprocess.TimeoutExpired:p.kill();p.wait();raise AssertionError("gateway failed to shut down")

try:
    for name in ("worker","alice","bob"):
        h=root/name;h.mkdir()
        config={"model":{"provider":"custom","base_url":f"http://127.0.0.1:{provider.server_port}/v1","default":"fixture-"+name},
                "terminal":{"backend":"local","cwd":str(work if name=="worker" else root)},
                "plugins":{"security":{"scan_on_install":False}},"agent":{"max_turns":4}}
        (h/"config.yaml").write_text(yaml.safe_dump(config))
        (h/".env").write_text("OPENAI_API_KEY=fixture\n");(h/".env").chmod(0o600)
        cli(name,"plugins","install","file://"+plugin,"--enable")
        cli(name,"link","--help")
        cmd=["link","setup","--helper",helper,"--region-file",region,"--json"]
        if name=="worker":cmd.append("--receive")
        assert result(cli(name,*cmd))["configured"]
        assert result(cli(name,*cmd))["configured"]  # idempotent setup
    worker=start("worker");alice=start("alice");bob=start("bob")
    invite=result(cli("worker","link","invite","--json"))["invitation"]
    joined=result(cli("alice","link","join","--name","spark","--stdin","--json",input=invite+"\n"))
    assert joined["state"]=="trusted",joined
    invite2=result(cli("worker","link","invite","--json"))["invitation"]
    assert result(cli("bob","link","join","--name","spark","--stdin","--json",input=invite2+"\n"))["state"]=="trusted"
    assert cli("bob","link","join","--name","replay","--stdin",input=invite+"\n",ok=False).returncode!=0
    assert result(cli("alice","link","status","spark","--json"))["peers"][0]["a2a"]=="ready"
    cli("alice","tools","enable","a2a","--platform","cli")
    # Existing tool dispatch in a regular Hermes session, not a handwritten peer config.
    chat=cli("alice","chat","--query","Ask spark to run its test suite and summarize.",timeout=140)
    (root/"chat-output.txt").write_text(chat.stdout+chat.stderr)
    assert "LINK-OK" in chat.stdout,chat.stdout+chat.stderr
    assert (work/"executions").read_text()=="1"
    assert result(cli("alice","link","tasks","--json"))["submissions"][0]["remote_id"]
    stop(alice);stop(worker)
    worker=start("worker");alice=start("alice")
    assert result(cli("alice","link","status","spark","--json"))["peers"][0]["a2a"]=="ready"
    peers=result(cli("worker","link","list","--json"))["peers"]
    revoked=next(p["name"] for p in peers if p["identity"]==peers[0]["identity"])
    assert result(cli("worker","link","revoke",revoked,"--json"))["state"]=="revoked"
    states=[result(cli(n,"link","status","spark","--json"))["peers"][0]["a2a"] for n in ("alice","bob")]
    assert sorted(states)==["ready","unavailable"],states
    for name in ("alice","bob","worker"):
        assert result(cli(name,"link","disable","--json"))["enabled"] is False
    print("PASS: native plugin install/setup, gateway lifecycle, two enrollments, replay rejection, named agent task once, journal, restart, isolated revocation and disable")
    print("Evidence directory:",root)
finally:
    for p in processes:
        if p.poll() is None:
            p.terminate()
            try:p.wait(timeout=15)
            except subprocess.TimeoutExpired:p.kill();p.wait()
    provider.shutdown();provider.server_close()

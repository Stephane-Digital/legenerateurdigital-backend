"""Operator GUI, stdlib only. Pinned TEST HTTPS, no secret output or files."""
import hashlib
import json
import re
import ssl
import urllib.request
import urllib.error
from uuid import UUID,uuid4

BASE="https://lgd-trial-shield-backend-test.onrender.com"
ROOT="/_test/b73c3d/"

class Failure(RuntimeError):
    pass

def check(ok,code):
    if not ok:
        raise Failure(code)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

class Api:
    def __init__(self,key,admin):
        check(bool(re.fullmatch(r"[A-Za-z0-9_-]{48,256}",key)) and
              bool(re.fullmatch(r"[A-Za-z0-9_-]{48,256}",admin)) and key!=admin,"KEY_FORMAT")
        self.key=key
        self.admin=admin
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    def request(self,method,path,*,token=None,data=None,content_type=None,operator=False,access=True):
        check(path.startswith("/") and not path.startswith("//") and not any(x in path for x in ("?","#","\\",":")),"PATH")
        headers={"Accept":"application/json"}
        if access:
            headers["X-LGD-Preprod-Key"]=self.key
        if operator:
            headers["X-LGD-Admin-Key"]=self.admin
        if token:
            headers["Authorization"]="Bearer "+token
        if content_type:
            headers["Content-Type"]=content_type
        req=urllib.request.Request(BASE+path,data=data,headers=headers,method=method)
        try:
            with self.opener.open(req,timeout=90) as response:
                return response.status,response.read(1024*1024)
        except urllib.error.HTTPError as e:
            code=e.code
            e.close()
            return code,b""
        except Exception:
            raise Failure("NETWORK_ERROR") from None

def expect(api,method,path,status=200,**kw):
    code,body=api.request(method,path,**kw)
    check(code==status,"HTTP_"+str(code)+"_EXPECTED_"+str(status)+"_"+method+"_"+path.split("/")[-1][:20])
    return body

def js(body):
    try:
        return json.loads(body)
    except Exception:
        raise Failure("INVALID_JSON") from None

def payload(run,label):
    return ("LGD B73C3D synthetic "+label+" "+run.hex).encode()

def operator(api,run,action):
    return js(expect(api,"POST",ROOT+str(run)+"/"+action,operator=True,data=b""))

def login(api,accounts):
    tokens=[]
    for row in accounts:
        body=json.dumps({"email":row["email"],"password":row["password"]}).encode()
        res=js(expect(api,"POST","/auth/login",data=body,content_type="application/json"))
        check(res["user"]["email"]==row["email"] and not res["user"]["is_admin"],"IDENTITY")
        token=res["access_token"]
        check(js(expect(api,"GET","/auth/me",token=token))["email"]==row["email"],"ME")
        tokens.append(token)
    return tokens

def health(api):
    h=js(expect(api,"GET","/health",access=False))
    check(h.get("environment")=="test" and h.get("database")=="verified" and
          h.get("external_services")=="r2_test_only" and h.get("business_storage")=="ready","HEALTH")

def status(api,token,reason):
    s=js(expect(api,"GET","/ai-quota/status",token=token))
    check(s.get("access_reason")==reason,"ACCESS_REASON")
    check((s.get("available",0)>0)==(reason=="active"),"QUOTA")

def assets(api,token):
    return js(expect(api,"GET","/business-assets",token=token))["items"]

def verify_files(api,run,tokens,*,cached):
    ids=[]
    for label,token in zip(("A","B"),tokens):
        items=assets(api,token)
        expected=payload(run,label)
        check(len(items)==1 and items[0]["state"]=="ready" and items[0]["filename"]=="b73c3d-"+label+".txt"
              and items[0]["sha256"]==hashlib.sha256(expected).hexdigest(),"ASSET_METADATA")
        aid=str(UUID(items[0]["id"]))
        ids.append(aid)
        path="/business-assets/"+aid
        check(expect(api,"GET",path+"/download",token=token)==expected,"FILE_INTEGRITY")
        res=js(expect(api,"POST",path+"/extract",token=token,data=b""))
        check(res.get("memory_hit") is cached and res.get("sha256")==hashlib.sha256(expected).hexdigest()
              and res.get("text")==expected.decode(),"EXTRACTION")
    check(ids[0]!=ids[1],"ASSET_ID")
    for i,token in enumerate(tokens):
        other="/business-assets/"+ids[1-i]
        expect(api,"GET",other+"/download",404,token=token)
        expect(api,"POST",other+"/extract",404,token=token,data=b"")
        expect(api,"DELETE",other,404,token=token)
    return ids

def run_d(api,run,report):
    health(api)
    expect(api,"GET","/business-assets",401,access=False)
    expect(api,"GET","/business-assets",401)
    expect(api,"POST",ROOT+str(run)+"/create",403,data=b"")
    accounts=operator(api,run,"create")["accounts"]
    tokens=login(api,accounts)
    report("LOGIN A+B / DOUBLE AUTH OK")
    for label,token in zip(("A","B"),tokens):
        status(api,token,"active")
        boundary=uuid4().hex
        body=("--"+boundary+"\r\nContent-Disposition: form-data; name=\"file\"; filename=\"b73c3d-"+label+
              ".txt\"\r\nContent-Type: text/plain\r\n\r\n").encode()+payload(run,label)+("\r\n--"+boundary+"--\r\n").encode()
        expect(api,"POST","/business-assets",201,token=token,data=body,
               content_type="multipart/form-data; boundary="+boundary)
    verify_files(api,run,tokens,cached=False)
    report("REAL UPLOAD / READ / EXTRACTION / CROSS ACCOUNT REFUSAL OK")
    check(operator(api,run,"conflict")=={"provider_status":412,"original_unchanged":True},"CONDITIONAL_WRITE")
    report("R2 412 / ORIGINAL INTACT OK")
    check(operator(api,run,"expire").get("expired"),"EXPIRE")
    status(api,tokens[0],"trial_expired")
    status(api,tokens[1],"active")
    verify_files(api,run,tokens,cached=True)
    report("TRIAL EXPIRY / ZERO AVAILABLE / ASSETS AND MEMORY INTACT OK")
    check(operator(api,run,"reactivate").get("reactivated"),"REACTIVATE")
    status(api,tokens[0],"active")
    verify_files(api,run,tokens,cached=True)
    report("REACTIVATION / ASSETS AND MEMORY INTACT OK")
    report("LGD B73C3D HTTP SUCCESS - KEEP FIXTURES FOR RESTART")

def run_e(api,run,report):
    health(api)
    tokens=login(api,operator(api,run,"resume")["accounts"])
    for token in tokens:
        status(api,token,"active")
    ids=verify_files(api,run,tokens,cached=True)
    report("AFTER RESTART: NEW LOGIN / PERSISTED FILES / MEMORY / ISOLATION OK")
    for token,aid in zip(tokens,ids):
        check(js(expect(api,"DELETE","/business-assets/"+aid,token=token)).get("ok"),"DELETE")
        check(not assets(api,token),"DELETE_METADATA")
        expect(api,"GET","/business-assets/"+aid+"/download",404,token=token)
    check(operator(api,run,"cleanup").get("cleanup"),"CLEANUP")
    report("LGD B73C3E CLEANUP SUCCESS - DISARM DIAGNOSTIC")

def main():
    import tkinter as tk
    from tkinter import ttk,messagebox
    import threading
    root=tk.Tk()
    root.title("LGD - Diagnostic Render TEST uniquement")
    frame=ttk.Frame(root,padding=16)
    frame.grid(sticky="nsew")
    ttk.Label(frame,text="Render TEST uniquement - aucune cle R2 a saisir").grid(row=0,column=0,columnspan=2,sticky="w")
    fields=[]
    for i,label in enumerate(("LGD_PREPROD_ACCESS_KEY","LGD_PREPROD_ADMIN_KEY","Identifiant du diagnostic"),1):
        ttk.Label(frame,text=label).grid(row=i,column=0,sticky="w",pady=4)
        field=ttk.Entry(frame,width=50,show="*" if i<3 else "")
        field.grid(row=i,column=1,sticky="ew",pady=4)
        fields.append(field)
    fields[2].insert(0,str(uuid4()))
    output=tk.Text(frame,width=82,height=14,state="disabled")
    output.grid(row=5,column=0,columnspan=2,pady=8)
    def report(line):
        def append():
            output.configure(state="normal");output.insert("end",line+"\n");output.see("end");output.configure(state="disabled")
        root.after(0,append)
    buttons=[]
    def launch(which):
        try:
            api=Api(fields[0].get().strip(),fields[1].get().strip())
            run=UUID(fields[2].get().strip())
            check(run.version==4,"RUN_ID")
        except Exception:
            messagebox.showerror("Configuration","Verifier les deux cles TEST et l'identifiant.")
            return
        if which=="E" and not messagebox.askyesno("Confirmation","As-tu redemarre Render TEST depuis le test D reussi ? E efface ensuite uniquement les deux fichiers fictifs et comptes de ce diagnostic."):
            return
        for button in buttons:
            button.configure(state="disabled")
        report("RUN "+str(run)+" / TEST "+which)
        def work():
            try:
                (run_d if which=="D" else run_e)(api,run,report)
            except Failure as exc:
                report("LGD DIAGNOSTIC FAILED "+str(exc))
            except Exception:
                report("LGD DIAGNOSTIC FAILED UNEXPECTED_ERROR")
            finally:
                root.after(0,lambda:[b.configure(state="normal") for b in buttons])
        threading.Thread(target=work,daemon=True).start()
    for i,(label,phase) in enumerate((("Test D - creer et verifier","D"),("Test E - apres redemarrage / nettoyer","E"))):
        b=ttk.Button(frame,text=label,command=lambda p=phase:launch(p));b.grid(row=4,column=i,pady=8,sticky="ew");buttons.append(b)
    root.mainloop()

if __name__=="__main__":
    main()

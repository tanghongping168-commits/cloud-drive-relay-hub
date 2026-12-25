"""Opt-in single-file live acceptance; separate from authentication-only preview.

Uses the actual account lease, vault and Quark adapter. No production DB, private
inventory, downloads, deletion, automatic write retries or settlement claims.
"""
import argparse
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
SOURCE={"url":"https://pan.quark.cn/s/d060f7f350e8",
        "pwd_id":"d060f7f350e8","parent":"e991dae2d36f44efb2d4502172832da0",
        "fid":"c72ac640bf404dc4b65e40b53f6502ed","file_name":"version-info.txt","size":1232,
        "reference":"https://github.com/Wan-1230/N-link/blob/042b5214de661819a5c257adda81f0863498706f/README.md"}
QR_ENDPOINTS={("uop.quark.cn","/cas/ajax/getTokenForQrcodeLogin"),
              ("uop.quark.cn","/cas/ajax/getServiceTicketByQrcodeToken"),
              ("pan.quark.cn","/account/info"),("pan.quark.cn","/list"),
              ("drive-pc.quark.cn","/1/clouddrive/file/sort"),("drive.quark.cn","/1/clouddrive/member")}
BASE="https://drive-pc.quark.cn/1/clouddrive"


class ScopeBlocked(Exception):
    pass


def identifier(value):
    if not isinstance(value,str) or value=="0" or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}",value):
        raise ScopeBlocked("Invalid provider identifier")
    return value


class LiveScope:
    """Every network operation is checked before it can leave this process."""
    def __init__(self,directory):
        self.directory=directory
        self.parent=None
        self.saved=[]
        self.tasks=set()
        self.share_id=None
        self.recipient_pwd=None
        self.writes={"directory":0,"save":0,"share":0}
        self.requests=[]
        self.deadline=None
        self.fence=lambda:None

    def authorize(self,session,method,url,options):
        parsed=urlsplit(url)
        if (parsed.scheme!="https" or parsed.port not in {None,443} or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ScopeBlocked("Fixed HTTPS endpoints required")
        method=method.upper();endpoint=(parsed.hostname,parsed.path)
        if getattr(session,"_pan_qr_auth",False) and method=="GET" and endpoint in QR_ENDPOINTS:
            return "qr"
        if not getattr(session,"_pan_live_acceptance",False):
            raise ScopeBlocked("Unmarked session")
        self.fence()
        if self.deadline is not None and time.monotonic()>=self.deadline:
            raise ScopeBlocked("Live time budget exhausted")
        if len(self.requests)>=80:
            raise ScopeBlocked("Live request budget exhausted")
        params=options.get("params") or {};body=options.get("json") or {}
        if not isinstance(params,dict) or not isinstance(body,dict):
            raise ScopeBlocked("Structured requests required")
        source_ids={SOURCE["pwd_id"]}
        if self.recipient_pwd:
            source_ids.add(self.recipient_pwd)
        write=None
        if endpoint==("drive-pc.quark.cn","/1/clouddrive/share/sharepage/token") and method=="POST":
            allowed=body=={"pwd_id":body.get("pwd_id"),"passcode":""} and body.get("pwd_id") in source_ids
        elif endpoint==("drive-pc.quark.cn","/1/clouddrive/share/sharepage/detail") and method=="GET":
            parent=SOURCE["parent"] if params.get("pwd_id")==SOURCE["pwd_id"] else "0"
            allowed=(params.get("pwd_id") in source_ids and str(params.get("pdir_fid"))==parent
                     and params.get("_page")==1 and str(params.get("_size"))=="50")
        elif endpoint==("drive-pc.quark.cn","/1/clouddrive/file") and method=="POST":
            allowed=body=={"pdir_fid":"0","file_name":self.directory,"dir_path":"","dir_init_lock":False}
            write="directory"
        elif endpoint==("drive.quark.cn","/1/clouddrive/share/sharepage/save") and method=="POST":
            allowed=(self.parent not in {None,"0"} and set(body)=={"fid_list","fid_token_list","to_pdir_fid","pwd_id","stoken","pdir_fid","scene"}
                     and body.get("fid_list")==[SOURCE["fid"]]
                     and body.get("to_pdir_fid")==self.parent and body.get("pwd_id")==SOURCE["pwd_id"]
                     and body.get("pdir_fid")==SOURCE["parent"] and body.get("scene")=="link"
                     and isinstance(body.get("stoken"),str) and 1<=len(body["stoken"])<=4096
                     and isinstance(body.get("fid_token_list"),list) and len(body["fid_token_list"])==1
                     and isinstance(body["fid_token_list"][0],str) and 1<=len(body["fid_token_list"][0])<=4096)
            write="save"
        elif endpoint==("drive-pc.quark.cn","/1/clouddrive/task") and method=="GET":
            allowed=params.get("task_id") in self.tasks
        elif endpoint==("drive-pc.quark.cn","/1/clouddrive/file/sort") and method=="GET":
            allowed=self.parent not in {None,"0"} and params.get("pdir_fid")==self.parent and params.get("_page")==1 and params.get("_size")==50
        elif endpoint==("drive-pc.quark.cn","/1/clouddrive/share") and method=="POST":
            allowed=bool(self.saved) and body=={"fid_list":self.saved,"title":self.directory,"url_type":1,"expired_type":2}
            write="share"
        elif endpoint==("drive-pc.quark.cn","/1/clouddrive/share/password") and method=="POST":
            allowed=bool(self.share_id) and body=={"share_id":self.share_id}
        else:
            allowed=False
        if not allowed or write and self.writes[write]!=0:
            raise ScopeBlocked("Operation outside selected test scope")
        if write:
            # Consume before sending: an uncertain write cannot be replayed.
            self.writes[write]+=1
        self.requests.append({"method":method,"path":parsed.path,"write":write})
        return "live"

    def transport(self,original):
        def request(session,method,url,*args,**options):
            kind=self.authorize(session,method,url,options)
            options.update(allow_redirects=False,verify=True,timeout=(3.05,12))
            if kind=="qr":
                return original(session,method,url,*args,**options)
            options["stream"]=True
            response=original(session,method,url,*args,**options)
            try:
                if 300<=response.status_code<400:
                    raise ScopeBlocked("Provider redirect refused")
                parts=[];size=0
                for chunk in response.iter_content(8192):
                    size+=len(chunk)
                    if size>262144:
                        raise ScopeBlocked("Provider response exceeds budget")
                    parts.append(chunk)
                response._content=b"".join(parts)
                response._content_consumed=True
                return response
            finally:
                response.close()
        return request


def data(response):
    if (not isinstance(response,dict) or type(response.get("status")) is not int or response["status"]!=200
            or "code" in response and (type(response["code"]) is not int or response["code"]!=0)
            or not isinstance(response.get("data"),dict)):
        raise ScopeBlocked("Provider response not successful")
    return response["data"]


def selected_source(client):
    token=client.get_stoken(SOURCE["pwd_id"])
    if not token:
        raise ScopeBlocked("Public test share unavailable")
    value=data(client._request("GET",BASE+"/share/sharepage/detail",params={
        "pr":"ucpro","fr":"pc","pwd_id":SOURCE["pwd_id"],"stoken":token,
        "pdir_fid":SOURCE["parent"],"_page":1,"_size":50}))
    files=value.get("list")
    if not isinstance(files,list):
        raise ScopeBlocked("Public source list invalid")
    matches=[f for f in files if isinstance(f,dict) and f.get("fid")==SOURCE["fid"]]
    if len(matches)!=1:
        raise ScopeBlocked("Selected public file missing or ambiguous")
    item=matches[0]
    if (item.get("file_name")!=SOURCE["file_name"] or type(item.get("size")) is not int
            or item["size"]!=SOURCE["size"] or item.get("file") is not True
            or not isinstance(item.get("share_fid_token"),str) or not item["share_fid_token"]):
        raise ScopeBlocked("Public file metadata changed")
    return token,item


def execute(client,scope,record):
    token,item=selected_source(client);record("source_verified")
    created=data(client.create_dir(scope.directory))
    if "file_name" in created and created["file_name"]!=scope.directory:
        raise ScopeBlocked("Created directory name mismatch")
    scope.parent=identifier(created["fid"])
    record("directory_created",directory_id=scope.parent)
    task=identifier(client.save_task_id(SOURCE["pwd_id"],token,[SOURCE["fid"]],[item["share_fid_token"]],
        scope.parent,source_parent_id=SOURCE["parent"]))
    scope.tasks.add(task);record("save_submitted",save_task_id=task)
    result=data(client.task(task));saved=(result.get("save_as") or {}).get("save_as_top_fids")
    if result.get("task_id") not in {None,task} or not isinstance(saved,list) or len(saved)!=1:
        raise ScopeBlocked("Saved file receipt incomplete")
    scope.saved=[identifier(saved[0])]
    if scope.saved==[SOURCE["fid"]]:
        raise ScopeBlocked("Original file cannot count as a new copy")
    listing=client.get_dir_file(scope.parent,page=1,size=50)
    if (not isinstance(listing,list) or len(listing)!=1 or listing[0].get("fid")!=scope.saved[0]
            or listing[0].get("file_name")!=SOURCE["file_name"] or listing[0].get("size")!=SOURCE["size"]):
        raise ScopeBlocked("Destination not the selected single file")
    record("copy_verified",saved_file_id=scope.saved[0],file_size=SOURCE["size"])
    task=identifier(client.share_task_id(scope.saved,scope.directory,expired_type=2))
    scope.tasks.add(task);record("share_submitted",share_task_id=task)
    shared=data(client.task(task))
    if shared.get("task_id") not in {None,task}:
        raise ScopeBlocked("Share task receipt mismatch")
    scope.share_id=identifier(shared.get("share_id"))
    link=client.get_share_link(scope.share_id);parsed=urlsplit(link)
    match=re.fullmatch(r"/s/([A-Za-z0-9_-]{1,128})",parsed.path)
    if parsed.scheme!="https" or parsed.hostname!="pan.quark.cn" or parsed.query or parsed.fragment or not match:
        raise ScopeBlocked("Share URL not an expected official link")
    if match[1]==SOURCE["pwd_id"]:
        raise ScopeBlocked("Original share cannot count as a new share")
    scope.recipient_pwd=match[1];record("share_created",requested_expiry_days=1)
    # Recipient verification uses a new empty session, never the account Cookie.
    from src.clients.quark_client import QuarkPanClient
    recipient=QuarkPanClient("");recipient.session.trust_env=False;recipient.session._pan_live_acceptance=True
    try:
        grant=recipient.get_stoken(scope.recipient_pwd)
        if not grant:
            raise ScopeBlocked("Recipient could not open test share")
        value=data(recipient._request("GET",BASE+"/share/sharepage/detail",params={"pr":"ucpro","fr":"pc",
            "pwd_id":scope.recipient_pwd,"stoken":grant,"pdir_fid":"0","_page":1,"_size":50}))
        files=value.get("list")
        if (not isinstance(files,list) or len(files)!=1 or files[0].get("fid")!=scope.saved[0]
                or files[0].get("file_name")!=SOURCE["file_name"] or files[0].get("size")!=SOURCE["size"]):
            raise ScopeBlocked("Recipient share is not the verified copy")
        record("passed",recipient_verified=True,share_url=link,requested_expiry_days=1)
    finally:
        recipient.session.close()


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider",choices=("quark","uc","aliyun"),default="quark")
    parser.add_argument("--reuse-aliyun-copy",type=Path,help="Previous isolated verified copy; one additional share attempt, no copy")
    parser.add_argument("--copy-account-database",type=Path,help="Read only the previous isolated account principal, never its key or credential")
    parser.add_argument("--port",type=int,default=5072)
    parser.add_argument("--output",required=True,type=Path,help="New absolute evidence directory")
    args=parser.parse_args(argv)
    if bool(args.reuse_aliyun_copy)!=bool(args.copy_account_database) or args.reuse_aliyun_copy and args.provider!="aliyun":
        parser.error("existing copy requires Aliyun and both proof paths")
    if not args.output.is_absolute() or args.output.exists() or not args.output.parent.is_dir():
        parser.error("output must be new and absolute with an existing parent")
    args.output.mkdir()
    state_directory=tempfile.TemporaryDirectory(prefix="pan-live-review-")
    database=str(Path(state_directory.name)/"review.db")
    # The legacy DB manager caches this path on import. Set the final disposable
    # path before importing any adapters/configuration, including public probes.
    os.environ.update(SQLITE_DB_PATH=database,PYTHON_DOTENV_DISABLED="1",
        SECRET_KEY=secrets.token_hex(32),ADMIN_USERNAME="admin",ADMIN_PASSWORD="Admin-Isolated-Review-2026",
        ADMIN_RESET_PASSWORD="",FORCE_RESET_PASSWORD="",WERKZEUG_RUN_MAIN="false",
        DISTRIBUTION_ENABLED="false",DISTRIBUTION_COOKIE_SECURE="false")
    from src.clients.quark_client import QuarkPanClient
    source,scope_type,client_type=SOURCE,LiveScope,QuarkPanClient
    source_check,executor=selected_source,execute
    cloud="夸克网盘"
    if args.provider=="uc":
        from scripts.uc_live_acceptance import SOURCE as uc_source, UcLiveScope, selected_source as uc_source_check, execute as uc_execute
        from src.clients.uc_client import UcPanClient
        source,scope_type,client_type=uc_source,UcLiveScope,UcPanClient
        source_check,executor=uc_source_check,uc_execute
        cloud="UC网盘"
    elif args.provider=="aliyun":
        from scripts.aliyun_live_acceptance import SOURCE as ali_source, AliyunLiveScope, AliyunLiveClient, selected_source as ali_source_check, execute as ali_execute
        source,scope_type,client_type=ali_source,AliyunLiveScope,AliyunLiveClient
        source_check,executor=ali_source_check,ali_execute
        cloud="阿里云盘"
    scope=scope_type("PanRelayLive_"+time.strftime("%Y%m%d",time.gmtime())+"_"+secrets.token_hex(4))
    if args.reuse_aliyun_copy:
        from scripts.aliyun_live_acceptance import prepare_existing_copy, execute_existing_copy
        prepare_existing_copy(scope,args.reuse_aliyun_copy,args.copy_account_database)
        source_check,executor=lambda client:None,execute_existing_copy
    report={"status":"waiting_for_authorization","provider":args.provider,"source":source,"directory":scope.directory,
            "steps":[],"scope":f"single public {source['size']}-byte file; one fresh directory and one one-day share",
            "release_approved":False,"production_modified":False,"file_deletions":False,
            "worker_and_settlement_verified":False}
    if args.reuse_aliyun_copy:
        report.update(reuses_verified_copy=True,scope="existing verified 810-byte copy; one additional one-day share attempt; no directory creation, copy or deletion")
    def record(stage,**details):
        report["status"]=stage;report["steps"].append({"stage":stage,"time":int(time.time()),**details})
        report["requests"]=list(scope.requests);report["write_counts"]=dict(scope.writes)
        temp=args.output/"status.tmp"
        temp.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        temp.replace(args.output/"verification.json")
        print("LIVE "+args.provider.upper()+": "+stage,flush=True)
    record("waiting_for_authorization")
    import requests
    from src.services.credential_vault import private_cloud_operation
    # Verify the chosen public fixture before asking the human to scan again.
    original=requests.sessions.Session.request
    with patch("requests.sessions.Session.request",new=scope.transport(original)),private_cloud_operation():
        public=client_type("");public.session.trust_env=False;public.session._pan_live_acceptance=True
        try:
            source_check(public)
        except Exception as error:
            record("source_unavailable",error_type=type(error).__name__)
            raise SystemExit(2) from None
        finally:
            public.session.close()
    with state_directory,ExitStack() as patches:
        patches.enter_context(patch("dotenv.load_dotenv"))
        patches.enter_context(patch("src.configs.logging_setup.setup_logging"))
        patches.enter_context(patch("src.services.scheduler_service.start_scheduler"))
        patches.enter_context(patch("requests.sessions.Session.request",new=scope.transport(original)))
        patches.enter_context(patch("curl_cffi.requests.Session.request",side_effect=ScopeBlocked("No curl transport in live acceptance")))
        if args.provider=="aliyun":
            # Only this disposable runner substitutes the marked native transport.
            patches.enter_context(patch.dict("src.services.account_pool_manager.CLOUD_CLIENT_MAP",{cloud:client_type}))
        from app import app
        from src.db.distribution import migrate,read_connection
        from src.services.tenant_service import register_agent
        from src.services.agent_account_service import transfer_account_client,_has_lease
        from scripts.run_distribution_admin_demo import deny_qr_demo_inspection
        from waitress import serve
        migrate(database,"127.0.0.1");secret=secrets.token_hex(32)
        app.config.update(DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=database,DISTRIBUTION_SECRET=secret,
            DISTRIBUTION_COOKIE_SECURE=False,DISTRIBUTION_COOKIE_NAME="live_"+args.provider+"_review_"+str(args.port),
            DISTRIBUTION_CREDENTIAL_KEYS={"review":base64.b64encode(secrets.token_bytes(32)).decode()},
            DISTRIBUTION_CREDENTIAL_ACTIVE_KEY="review",DISTRIBUTION_QR_LOGIN_ENABLED=args.provider=="quark",
            DISTRIBUTION_UC_QR_LOGIN_ENABLED=args.provider=="uc",
            DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED=args.provider=="aliyun",
            DISTRIBUTION_REPORT_EXPORT_ENABLED=False,DISTRIBUTION_MANAGED_DOMAIN="shops.test")
        app.context_processor(lambda:{"quark_live_acceptance":{"file_name":source["file_name"],"size":source["size"],"directory":scope.directory,"share_only":bool(args.reuse_aliyun_copy)}})
        patches.enter_context(patch("src.services.agent_account_service.inspect_account",new=deny_qr_demo_inspection))
        owner=register_agent("review.agent","Agent-Isolated-Review-2026",secrets.token_hex(16),"shops.test",secret,path=database)["tenant_id"]
        stopped=threading.Event()
        def watch():
            try:
                with app.app_context():
                    account=None
                    # Keep the local review ready while the user completes
                    # authorization. Provider I/O still has its own short budget.
                    while not stopped.is_set():
                        with read_connection(database) as conn:
                            rows=conn.execute("""SELECT a.account_id FROM agent_qr_authorizations a JOIN cloud_accounts c ON c.id=a.account_id
                                WHERE a.tenant_id=? AND a.status='completed' AND c.is_valid=1 AND c.cloud_name=?""",(owner,cloud)).fetchall()
                        if len(rows)==1:
                            account=rows[0][0];break
                        stopped.wait(1)
                    if account is None:
                        return
                    with transfer_account_client(owner,account,database) as handle,private_cloud_operation():
                        def fence():
                            if stopped.is_set():
                                raise ScopeBlocked("Live acceptance stopped")
                            with read_connection(database) as conn:
                                row=conn.execute("SELECT credential_generation,is_active,is_valid FROM cloud_accounts WHERE id=? AND tenant_id=?",(account,owner)).fetchone()
                                if (not row or row[0]!=handle.generation or row[1:]!=(1,1) or not _has_lease(conn,handle)):
                                    raise ScopeBlocked("Account lease or generation changed")
                        scope.fence=fence;scope.deadline=time.monotonic()+90
                        if args.provider=="aliyun":
                            scope.expected_subject=handle.row["provider_subject"]
                        handle.client.session.trust_env=False;handle.client.session._pan_live_acceptance=True
                        record("authorized")
                        executor(handle.client,scope,record)
            except Exception as error:
                # Never print provider errors/URLs/headers or decrypted credentials.
                details={}
                if args.provider=="aliyun":
                    from scripts.aliyun_live_acceptance import safe_http_failure
                    details=safe_http_failure(error)
                record("not_passed",error_type=type(error).__name__,uncertain_write=any(scope.writes.values()),**details)
        thread=threading.Thread(target=watch,name="single-quark-live-review",daemon=True);thread.start()
        print(f"Live single-file acceptance: http://127.0.0.1:{args.port}/agent",flush=True)
        print("Isolated agent: review.agent / Agent-Isolated-Review-2026",flush=True)
        try:
            serve(app,host="127.0.0.1",port=args.port,threads=4)
        finally:
            stopped.set();thread.join(20)


if __name__=="__main__":
    main()

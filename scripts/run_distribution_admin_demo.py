"""Real existing admin login/routes with a disposable database and no egress."""
import argparse
import base64
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
EXPORT_REVIEW_HOST="export-review.localhost"


def install_export_review(app):
    """Fail only a committed synthetic submission, once per existing role route."""
    from flask import jsonify, request
    paths={"/admin/api/distribution/reports/exports", "/agent-api/v1/reports/exports"}
    failed=set()
    lock=threading.Lock()

    @app.after_request
    def fail_first_committed_export(response):
        if request.method!="POST" or request.path not in paths or response.status_code not in {200,202}:
            return response
        with lock:
            if request.path in failed:
                return response
            failed.add(request.path)
        identity=response.get_json()["data"]["id"]
        print(f"EXPORT REVIEW: committed {identity} on {request.path}; injecting one HTTP 503",flush=True)
        failure=jsonify(success=False,code="DEMO_RESPONSE_FAILURE",message="隔离验收：模拟提交响应故障，请使用原请求重试")
        failure.status_code=503
        failure.headers["Cache-Control"]="no-store"
        failure.headers["X-Demo-Fault"]="committed-export-response"
        return failure


def deny_qr_demo_inspection(*args,**kwargs):
    from src.db.distribution import DistributionError
    raise DistributionError("DEMO_OPERATION_DISABLED", "当前为隔离扫码验收环境，未开放账号检测；原账号状态未修改", 503)


def seed_recovery_demo(database, owner, secret, *, aliyun=False):
    """Only synthetic records in the runner's disposable DB; never cloud I/O."""
    import time
    from src.db.distribution import transaction
    from src.db import transfer_jobs as jobs
    from src.services.shop_ticket_service import create_visitor,issue_tickets
    from src.services.delivery_service import request_delivery
    from src.services.distribution_admin_service import adjust_points
    from src.services.agent_account_service import create_account
    now=int(time.time());past=now-8*86400
    from src.db.distribution import read_connection
    with read_connection(database) as conn:
        actor=conn.execute("SELECT id FROM agent_users WHERE tenant_id=?",(owner,)).fetchone()[0]
    account=create_account(owner,{"cloud_name":"夸克网盘","account_name":"隔离核对模拟账号","credential":"not-a-real-credential","extra_data":None},actor,
                           path=database,request_key=secrets.token_hex(16),request_secret=secret)
    with transaction(database) as conn:
        conn.execute("UPDATE cloud_accounts SET is_valid=1,provider_subject='isolated-simulated-subject' WHERE id=? AND tenant_id=?",(account["id"],owner))
    adjust_points(owner,100,"隔离异常核对验收","admin:demo",secrets.token_hex(16),database,past)
    def receive(suffix,when,cloud="夸克网盘",host="pan.quark.cn"):
        visitor=create_visitor(owner,database,now=when)
        ticket=issue_tickets(owner,visitor,[{"source_url":"https://"+host+"/s/isolated-"+suffix,"title":"隔离核对："+suffix,"cloud_name":cloud}],database,now=when)[0]["result_id"]
        request_delivery(owner,visitor,ticket,secrets.token_hex(16),database,now=when)
        job=jobs.claim_job(database,now=when+1)
        jobs.mark_remote_started(job["id"],job["lease_token"],database,now=when+1)
        return job
    cleanup=receive("cleanup",past)
    jobs.record_remote_result(cleanup["id"],cleanup["lease_token"],{"file_id":"isolated-file","share_link":"https://pan.quark.cn/s/isolated-owned","name":"隔离模拟文件","credential_generation":1},database,now=past+1)
    resource=jobs.complete_job(cleanup["id"],cleanup["lease_token"],database,now=past+1)
    with transaction(database) as conn:
        conn.execute("""INSERT INTO resource_cleanup_jobs(resource_id,tenant_id,status,stage,error_code,created_at,updated_at)
            VALUES(?,?,'reconciliation','remote_started','REMOTE_DELETE_UNKNOWN',?,?)""",(resource,owner,now,now))
    for suffix in ("transfer-one","transfer-two"):
        job=receive(suffix,now)
        jobs.mark_uncertain(job["id"],job["lease_token"],database,now=now+1)
    orphan_account=create_account(owner,{"cloud_name":"UC网盘","account_name":"隔离孤儿文件模拟账号","credential":"not-a-real-credential","extra_data":None},actor,
        path=database,request_key=secrets.token_hex(16),request_secret=secret)
    with transaction(database) as conn:
        conn.execute("UPDATE cloud_accounts SET is_valid=1,provider_subject='isolated-orphan-subject' WHERE id=?",(orphan_account["id"],))
    job=receive("orphan-file",past,"UC网盘","drive.uc.cn")
    from src.db import transfer_remote_files
    from types import SimpleNamespace
    with transaction(database) as conn:
        conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(orphan_account["id"],owner,"isolated-orphan-seed",past+60))
    transfer_remote_files.record(job["id"],job["lease_token"],"files",["isolated-orphan-file"],name="隔离模拟保存残留",path=database,now=past+1,
        handle=SimpleNamespace(tenant_id=owner,account_id=orphan_account["id"],generation=1,lease="isolated-orphan-seed"))
    with transaction(database) as conn:
        conn.execute("DELETE FROM agent_account_leases WHERE token='isolated-orphan-seed'")
    jobs.mark_uncertain(job["id"],job["lease_token"],database,now=past+1)
    jobs.recover_jobs(database,now=now)
    if aliyun:
        from src.db import aliyun_transfer_receipts as native
        account=create_account(owner,{"cloud_name":"阿里云盘","account_name":"隔离阿里回执模拟账号","credential":"not-a-real-credential","extra_data":None},actor,
            path=database,request_key=secrets.token_hex(16),request_secret=secret)
        with transaction(database) as conn:
            conn.execute("UPDATE cloud_accounts SET is_valid=1,provider_subject='isolated-aliyun-subject' WHERE id=?",(account["id"],))
        job=receive("aliyunnative",now,"阿里云盘","www.alipan.com")
        with transaction(database) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",(account["id"],owner,"isolated-aliyun-seed",now+60))
        handle=SimpleNamespace(tenant_id=owner,account_id=account["id"],generation=1,lease="isolated-aliyun-seed",
                               client=SimpleNamespace(drive_id="isolated-original-drive"))
        def record(event,evidence):
            native.record(job["id"],job["lease_token"],event,evidence,database,now=now+1,handle=handle)
        record("copy_planned",{"drive_id":"isolated-original-drive","parent_id":"root","share_id":"isolated","name":"隔离阿里复制回执",
            "items":[{"request_id":"0","source_id":"isolated-source-a"},{"request_id":"1","source_id":"isolated-source-b"}]})
        for i in range(2):
            record("copy_received",{"request_id":str(i),"file_id":"isolated-aliyun-file-"+str(i),"task_id":None if i==0 else "isolated-real-task-format"})
        transfer_remote_files.record(job["id"],job["lease_token"],"files",
            ["isolated-aliyun-file-0","isolated-aliyun-file-1"],name="隔离阿里复制回执",path=database,now=now+1,handle=handle)
        record("copy_completed",{"request_ids":["0","1"]})
        record("share_prepared",{"file_ids":["isolated-aliyun-file-0","isolated-aliyun-file-1"],"name":"隔离阿里复制回执"})
        with transaction(database) as conn:
            conn.execute("DELETE FROM agent_account_leases WHERE token='isolated-aliyun-seed'")
        jobs.mark_uncertain(job["id"],job["lease_token"],database,now=now+1)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=5009)
    parser.add_argument("--reports-demo",action="store_true",help="Seed local receipts and adjustment records only")
    parser.add_argument("--export-demo",action="store_true",help="Private synthetic CSV worker and 10001 action rows; never a release runtime")
    parser.add_argument("--export-review",action="store_true",help="Synthetic-only paused worker and first committed submit HTTP 503, no new control API")
    parser.add_argument("--recovery-demo",action="store_true",help="Seed synthetic uncertain transfer/cleanup cases, no cloud I/O")
    parser.add_argument("--storage-cleanup-demo",action="store_true",help="Consume the manual queue with cleanup disabled and no cloud I/O")
    parser.add_argument("--request-review",action="store_true",help="Seed one shop request and one MAIN request; no cloud I/O")
    parser.add_argument("--aliyun-receipts-demo",action="store_true",help="Add synthetic native receipt UI case; requires --recovery-demo")
    qr_mode=parser.add_mutually_exclusive_group()
    qr_mode.add_argument("--qr-login-demo",action="store_true",help="Synthetic QR UI/DB acceptance, not valid for real app scanning")
    qr_mode.add_argument("--qr-login-live",action="store_true",help="Allow only fixed official Quark authentication endpoints; no transfers, search or payment")
    qr_mode.add_argument("--uc-qr-login-live",action="store_true",help="Allow only fixed official UC authentication endpoints; no transfers, search or payment")
    qr_mode.add_argument("--aliyun-qr-login-live",action="store_true",help="Allow only fixed official Aliyun authentication endpoints; no transfers, search or payment")
    args=parser.parse_args()
    live_qr = args.qr_login_live or args.uc_qr_login_live or args.aliyun_qr_login_live
    if args.export_review and (not args.export_demo or not args.reports_demo or live_qr):
        parser.error("--export-review requires --export-demo --reports-demo and forbids live QR")
    if args.aliyun_receipts_demo and (not args.recovery_demo or live_qr):
        parser.error("--aliyun-receipts-demo requires --recovery-demo and forbids live QR")
    if args.storage_cleanup_demo and live_qr:
        parser.error("--storage-cleanup-demo forbids live QR")
    if args.request_review and live_qr:
        parser.error("--request-review forbids live QR")
    with tempfile.TemporaryDirectory(prefix="pan-admin-demo-") as directory:
        database=str(Path(directory)/"demo.db")
        os.environ.update(SQLITE_DB_PATH=database,PYTHON_DOTENV_DISABLED="1",SECRET_KEY=secrets.token_hex(32),
                          ADMIN_USERNAME="admin",ADMIN_PASSWORD="Admin-Isolated-Review-2026",
                          ADMIN_RESET_PASSWORD="",FORCE_RESET_PASSWORD="",WERKZEUG_RUN_MAIN="false",
                          DISTRIBUTION_ENABLED="false",DISTRIBUTION_COOKIE_SECURE="false")
        import requests
        original_request=requests.sessions.Session.request
        qr_endpoints={
            ("uop.quark.cn","/cas/ajax/getTokenForQrcodeLogin"),
            ("uop.quark.cn","/cas/ajax/getServiceTicketByQrcodeToken"),
            ("pan.quark.cn","/account/info"),("pan.quark.cn","/list"),
            ("drive-pc.quark.cn","/1/clouddrive/file/sort"),("drive.quark.cn","/1/clouddrive/member")}
        if args.uc_qr_login_live:
            from src.clients.uc_qr_client import LOGIN_ENDPOINTS
        if args.aliyun_qr_login_live:
            from src.clients.aliyun_qr_client import LOGIN_ENDPOINTS as ALIYUN_LOGIN_ENDPOINTS
        def limited_request(session,method,url,*parameters,**options):
            parsed=urlsplit(url)
            if (args.aliyun_qr_login_live and getattr(session,"_pan_aliyun_qr_auth",False)
                    and ALIYUN_LOGIN_ENDPOINTS.get(url)==method.upper()
                    and options.get("allow_redirects") is False and options.get("verify") is True):
                return original_request(session,method,url,*parameters,**options)
            if (args.uc_qr_login_live and getattr(session,"_pan_uc_qr_auth",False) and method.upper()=="GET"
                    and url in LOGIN_ENDPOINTS and options.get("allow_redirects") is False):
                return original_request(session,method,url,*parameters,**options)
            if (args.qr_login_live and getattr(session,"_pan_qr_auth",False) and method.upper()=="GET"
                    and parsed.scheme=="https" and parsed.port in {None,443} and not parsed.username and not parsed.password
                    and (parsed.hostname,parsed.path) in qr_endpoints):
                return original_request(session,method,url,*parameters,**options)
            raise requests.ConnectionError("Demo blocks outbound network")
        with ExitStack() as patches:
            patches.enter_context(patch("dotenv.load_dotenv"))
            patches.enter_context(patch("src.configs.logging_setup.setup_logging"))
            patches.enter_context(patch("src.services.scheduler_service.start_scheduler"))
            patches.enter_context(patch("requests.sessions.Session.request",new=limited_request))
            patches.enter_context(patch("curl_cffi.requests.Session.request",side_effect=requests.ConnectionError("Demo blocks outbound network")))
            from app import app
            from src.db.distribution import migrate
            from src.services.tenant_service import register_agent
            from waitress import serve
            migrate(database,"127.0.0.1")
            secret=secrets.token_hex(32)
            app.config.update(DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=database,
                              DISTRIBUTION_SECRET=secret,DISTRIBUTION_COOKIE_SECURE=False,
                              DISTRIBUTION_CREDENTIAL_KEYS={"demo":base64.b64encode(secrets.token_bytes(32)).decode()},
                              DISTRIBUTION_CREDENTIAL_ACTIVE_KEY="demo",
                              DISTRIBUTION_QR_LOGIN_ENABLED=args.qr_login_demo or args.qr_login_live,
                              DISTRIBUTION_UC_QR_LOGIN_ENABLED=args.uc_qr_login_live,
                              DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED=args.aliyun_qr_login_live,
                              DISTRIBUTION_REPORT_EXPORT_ENABLED=args.export_demo,
                              DISTRIBUTION_MANAGED_DOMAIN="shops.test")
            if args.qr_login_demo or live_qr:
                app.config["DISTRIBUTION_COOKIE_NAME"]="agent_session_qr_"+str(args.port)
                app.context_processor(lambda:{"qr_login_preview":True})
                patches.enter_context(patch("src.services.agent_account_service.inspect_account",new=deny_qr_demo_inspection))
            if args.qr_login_demo:
                class DemoQR:
                    def __init__(self,state=None):
                        self.state=state
                    def create(self):
                        return {"token":"DEMO-NOT-A-REAL-LOGIN-"+secrets.token_hex(8),"cookies":[]}
                    def poll(self):
                        return {"status":"ready","state":{"credential":"__pus=demo-not-real; __puus=demo-not-real",
                            "subject":"demo-subject-"+self.state["token"],"nickname":"模拟扫码账号（非真实登录）",
                            "total_space_bytes":1000,"used_space_bytes":100}}
                    def close(self):
                        pass
                patches.enter_context(patch("src.clients.quark_qr_client.QuarkQRClient",DemoQR))
                app.context_processor(lambda:{"qr_login_demo":True})
            if args.qr_login_live:
                # Opt-in local diagnostics contain fixed stage flags only.
                import logging
                logging.getLogger("src.clients.quark_qr_client").setLevel(logging.INFO)
                print("QUARK AUTH ONLY: real official QR login; encrypted temporary DB; all transfers, search and payment remain blocked.",flush=True)
            if args.uc_qr_login_live:
                print("UC AUTH ONLY: fixed official authentication endpoints and disposable encrypted DB.",flush=True)
            if args.aliyun_qr_login_live:
                print("ALIYUN AUTH ONLY: fixed official passport/account endpoints and disposable encrypted DB.",flush=True)
            owner=register_agent("review.agent","Agent-Isolated-Review-2026",secrets.token_hex(16),"shops.test",secret,path=database)["tenant_id"]
            if args.request_review:
                from src.db.distribution import transaction
                from src.db.resource_requests import create_resource_request, submit_shop_request
                from src.services.shop_ticket_service import create_visitor
                # This hostname, the agent and MAIN share a single disposable database.
                with transaction(database) as conn:
                    conn.execute("""UPDATE tenant_domains SET hostname='requests.shops.localhost',status='active'
                        WHERE tenant_id=? AND kind='managed'""", (owner,))
                app.config["DISTRIBUTION_SHOPS_READY"] = True
                patches.enter_context(patch("src.services.system_config_service.is_resource_request_enabled",return_value=True))
                patches.enter_context(patch("src.services.system_config_service.is_frontend_enabled",return_value=True))
                patches.enter_context(patch("src.services.shop_search_service.discover_batches",side_effect=lambda *a,**kw: iter(())))
                visitor=create_visitor(owner,database)
                submit_shop_request(owner,visitor,secrets.token_hex(16),{"resource_name":"隔离店铺求片","contact":"fixture@example.test","note":"总站可见备注"},database)
                if not create_resource_request("隔离总站求片")[0]:
                    raise RuntimeError("Could not seed MAIN request fixture")
            if args.reports_demo:
                from src.services.shop_ticket_service import create_visitor,issue_tickets
                from src.services.delivery_service import request_delivery
                from src.services.distribution_admin_service import adjust_points
                visitor=create_visitor(owner,database)
                ticket=issue_tickets(owner,visitor,[{"source_url":"https://pan.quark.cn/s/demo-source-only","title":"隔离报表记录","cloud_name":"夸克网盘"}],database)[0]["result_id"]
                for _ in range(35):
                    request_delivery(owner,visitor,ticket,secrets.token_hex(16),database)
                    adjust_points(owner,1,"隔离报表验收","admin:demo",secrets.token_hex(16),database)
                print("REPORT DEMO: simulated original-link receipts and internal adjustments, no payment or cloud I/O.",flush=True)
            if args.recovery_demo:
                with app.app_context():
                    seed_recovery_demo(database,owner,secret,aliyun=args.aliyun_receipts_demo)
                print("RECOVERY DEMO: synthetic remote outcomes only, no real cloud files or deletion.",flush=True)
            if args.storage_cleanup_demo:
                from src.db.system_configs import set_config_value
                from src.services.scheduler_service import reload_storage_cleanup_job, run_requested_storage_cleanup
                from apscheduler.schedulers.background import BackgroundScheduler
                if not set_config_value("storage_cleanup_config", {"enabled": False}):
                    raise RuntimeError("Cleanup preview settings unavailable")
                cleanup_scheduler = BackgroundScheduler()
                cleanup_scheduler.add_job(lambda: None, "interval", hours=12, id="cleanup_all_storage")
                cleanup_scheduler.add_job(reload_storage_cleanup_job, "interval", seconds=1, args=[cleanup_scheduler])
                cleanup_scheduler.add_job(run_requested_storage_cleanup, "interval", seconds=4)
                cleanup_scheduler.start()
                patches.callback(cleanup_scheduler.shutdown)
            stop_exports=threading.Event()
            export_thread=None
            if args.export_demo:
                import time
                from src.db.distribution import transaction
                from src.services import report_export_service as exports
                with transaction(database) as conn:
                    if args.export_review:
                        conn.execute("INSERT INTO tenant_domains(tenant_id,hostname,kind,status) VALUES('MAIN',?,'main','active')", (EXPORT_REVIEW_HOST,))
                    conn.executemany("""INSERT INTO distribution_admin_actions(actor,request_key,request_digest,action,target,reason,result,created_at)
                        VALUES('admin:synthetic',?,'synthetic','demo.export','synthetic',?,'{}',?)""",
                        [("export-demo-"+str(i),"Synthetic export row "+str(i),int(time.time())) for i in range(10001)])
                def export_loop():
                    while not stop_exports.is_set():
                        try:
                            if not args.export_review:
                                exports.run_one(database,stopped=stop_exports.is_set)
                            exports.cleanup(database)
                        except Exception:
                            print("Synthetic export operation failed; no production data involved",flush=True)
                        stop_exports.wait(0.5)
                export_thread=threading.Thread(target=export_loop,name="synthetic-report-export",daemon=True)
                export_thread.start()
                app.context_processor(lambda:{"export_demo":True})
                if args.export_review:
                    install_export_review(app)
                    app.context_processor(lambda:{"export_review":True})
                    print(f"EXPORT REVIEW: http://{EXPORT_REVIEW_HOST}:{args.port}/login; synthetic CSV worker paused, first successful create per role returns HTTP 503.",flush=True)
                    print(f"EXPORT REVIEW DATABASE: {database}",flush=True)
                print("EXPORT DEMO: disposable DB/files only; 10001 synthetic action rows. Not production release approval; verify target runtime separately.",flush=True)
            print(f"Temporary admin acceptance: http://127.0.0.1:{args.port}/login",flush=True)
            print("DEMO ONLY: admin / Admin-Isolated-Review-2026. No search, transfers, deletion, payment, DNS or production database.",flush=True)
            try:
                serve(app,host="127.0.0.1",port=args.port,threads=4)
            finally:
                stop_exports.set()
                if export_thread is not None:
                    export_thread.join(150)


if __name__=="__main__":
    main()

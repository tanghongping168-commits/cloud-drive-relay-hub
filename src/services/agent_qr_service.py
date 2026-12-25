"""Session-bound, fenced cloud authorization. No DB write lock over provider I/O."""
import hashlib
import hmac
import json
import re
import secrets
import time

from src.db.distribution import DistributionError, transaction
from src.services import agent_account_service as accounts
from src.services.credential_vault import CredentialVault
from src.services.tenant_service import validate_key

CLOUD = "夸克网盘"
UC_CLOUD = "UC网盘"
ALIYUN_CLOUD = "阿里云盘"
QR_PLATFORMS = (CLOUD, UC_CLOUD, ALIYUN_CLOUD)
ACTIVE = ("creating", "waiting", "polling", "ready")
QR_SECONDS = 120
READY_SECONDS = 300
LEASE_SECONDS = 90
ERROR_MESSAGES = {
    "QR_PROVIDER_INVALID":"网盘授权返回格式不兼容，账号未绑定；请重新获取二维码，仍失败时联系管理员",
    "QR_IDENTITY_UNAVAILABLE":"已收到手机确认，但未能核实网盘身份，账号未绑定；请联系管理员排查",
    "QR_PROVIDER_UNAVAILABLE":"连接网盘授权服务失败，账号未绑定；请重新获取二维码",
    "QR_PROVIDER_REJECTED":"网盘已拒绝此次授权或二维码已失效，账号未绑定；请重新获取二维码",
    "QR_COOKIE_INCOMPLETE":"网盘授权凭证不完整，账号未绑定；请重新获取二维码",
    "QR_OPERATION_UNKNOWN":"授权响应超时，账号未绑定；请重新获取二维码",
}


def _now(now):
    return int(time.time()) if now is None else int(now)


def _authorize(conn, owner, actor, session_hash, now):
    accounts._authorize(conn,owner,actor)
    if not isinstance(session_hash,str) or not re.fullmatch(r"[0-9a-f]{64}",session_hash):
        raise DistributionError("AUTH_REQUIRED", "请重新登录代理后台", 401)
    if not conn.execute("""SELECT 1 FROM agent_sessions s JOIN agent_users u ON u.id=s.user_id
        WHERE s.token_hash=? AND s.user_id=? AND u.tenant_id=? AND s.expires_at>?
        AND s.auth_version=u.auth_version AND u.status='active'""",(session_hash,actor,owner,now)).fetchone():
        raise DistributionError("AUTH_REQUIRED", "登录已失效，请重新登录", 401)


def _purge_expired(conn, now):
    conn.execute("""UPDATE agent_qr_authorizations SET status='expired',sealed_state=NULL,
        credential_key_version=NULL,lease_token=NULL,lease_until=NULL,updated_at=?
        WHERE expires_at<=? AND status IN ('creating','waiting','polling','ready')""",(now,now))


def _row(conn, owner, actor, session_hash, identity, now):
    _authorize(conn,owner,actor,session_hash,now)
    if not isinstance(identity,str) or not re.fullmatch(r"[0-9a-f]{32}",identity):
        raise DistributionError("INVALID_ARGUMENT", "授权任务无效")
    row=conn.execute("SELECT * FROM agent_qr_authorizations WHERE id=? AND tenant_id=? AND actor=? AND session_hash=?",(identity,owner,actor,session_hash)).fetchone()
    if not row:
        raise DistributionError("QR_NOT_FOUND", "授权任务不存在或已更换登录会话", 404)
    return row


def _seal(vault, owner, identity, state):
    # QR string IDs are disjoint from numeric cloud account IDs in the vault AAD.
    return vault.encrypt(owner,"qr:"+identity,1,{"credential":json.dumps(state,ensure_ascii=True,separators=(",",":")),"extra_data":None})


def decrypt_state(vault, row):
    value=vault.decrypt({"tenant_id":row["tenant_id"],"id":"qr:"+row["id"],"credential_generation":1,
        "credential_key_version":row["credential_key_version"],"credential":row["sealed_state"]})
    try:
        state=json.loads(value["credential"])
        if not isinstance(state,dict):
            raise ValueError()
        return state
    except (ValueError,TypeError,RecursionError):
        raise DistributionError("QR_STATE_INVALID", "授权状态异常，请重新获取二维码", 409) from None


def _public(row,vault):
    result={"id":row["id"],"status":row["status"],"cloud_name":row["cloud_name"],
        "account_name":row["account_name"],"expires_at":row["expires_at"],"poll_after_ms":2500}
    if row["status"]=="waiting":
        if row["cloud_name"] == UC_CLOUD:
            from src.clients.uc_qr_client import qr_url
        elif row["cloud_name"] == ALIYUN_CLOUD:
            from src.clients.aliyun_qr_client import qr_url
        else:
            from src.clients.quark_qr_client import qr_url
        result["qr_url"]=qr_url(decrypt_state(vault,row)["token"])
    elif row["status"]=="ready":
        result["nickname"]=decrypt_state(vault,row)["nickname"]
    elif row["status"]=="completed":
        result["account_id"]=row["account_id"]
    if row["error_code"]:
        result["code"]=row["error_code"]
        result["message"]=ERROR_MESSAGES.get(row["error_code"],"扫码授权未完成，账号未绑定；请重新获取二维码")
    return result


def _factory(cloud,factory,state=None):
    if factory is None:
        if cloud == UC_CLOUD:
            from src.clients.uc_qr_client import UcQRClient
            factory=UcQRClient
        elif cloud == ALIYUN_CLOUD:
            from src.clients.aliyun_qr_client import AliyunQRClient
            factory=AliyunQRClient
        else:
            from src.clients.quark_qr_client import QuarkQRClient
            factory=QuarkQRClient
    return factory(state)


def create_authorization(owner,actor,session_hash,data,key,secret,path=None,*,vault=None,factory=None,now=None,enabled_clouds=QR_PLATFORMS):
    validate_key(key)
    if (not isinstance(data,dict) or set(data)!={"cloud_name","account_name"}
            or data["cloud_name"] not in QR_PLATFORMS or data["cloud_name"] not in enabled_clouds):
        raise DistributionError("QR_UNSUPPORTED", "当前网盘未开放扫码授权，请使用手动凭证")
    cloud=data["cloud_name"]
    name=accounts._text(data["account_name"],160)
    if not isinstance(secret,str) or len(secret)<32:
        raise DistributionError("INSECURE_CONFIGURATION", "授权安全配置未完成", 503)
    vault=vault or CredentialVault.configured()
    timestamp=_now(now)
    digest=hmac.new(secret.encode(),json.dumps([owner,actor,cloud,name],ensure_ascii=True).encode(),hashlib.sha256).hexdigest()
    identity,lease=secrets.token_hex(16),secrets.token_hex(24)
    with transaction(path) as conn:
        _authorize(conn,owner,actor,session_hash,timestamp)
        _purge_expired(conn,timestamp)
        prior=conn.execute("SELECT * FROM agent_qr_authorizations WHERE session_hash=? AND request_key=?",(session_hash,key)).fetchone()
        if prior:
            if not hmac.compare_digest(prior["request_digest"],digest):
                raise DistributionError("IDEMPOTENCY_CONFLICT", "相同授权请求不能修改账号信息", 409)
            if prior["status"] in {"creating","polling"} and prior["lease_until"]<=timestamp:
                conn.execute("UPDATE agent_qr_authorizations SET status='failed',error_code='QR_OPERATION_UNKNOWN',sealed_state=NULL,credential_key_version=NULL,lease_token=NULL,lease_until=NULL WHERE id=?",(prior["id"],))
                prior=conn.execute("SELECT * FROM agent_qr_authorizations WHERE id=?",(prior["id"],)).fetchone()
            return _public(prior,vault)
        if conn.execute("SELECT count(*) FROM agent_qr_authorizations WHERE tenant_id=? AND status IN ('creating','waiting','polling','ready')",(owner,)).fetchone()[0]>=2:
            raise DistributionError("QR_LIMIT", "已有待完成的网盘授权，请先取消或等待过期", 409)
        if conn.execute("SELECT count(*) FROM cloud_accounts WHERE tenant_id=?",(owner,)).fetchone()[0]>=16:
            raise DistributionError("ACCOUNT_LIMIT", "每个店铺最多配置 16 个网盘账号", 409)
        conn.execute("""INSERT INTO agent_qr_authorizations(id,tenant_id,actor,session_hash,request_key,request_digest,
            cloud_name,account_name,status,lease_token,lease_until,expires_at,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,'creating',?,?,?,?,?)""",
            (identity,owner,actor,session_hash,key,digest,cloud,name,lease,timestamp+LEASE_SECONDS,timestamp+QR_SECONDS,timestamp,timestamp))
    return _remote(owner,actor,session_hash,identity,lease,secret,path,vault,factory,now,cloud=cloud,creating=True)


def poll_authorization(owner,actor,session_hash,identity,secret,path=None,*,vault=None,factory=None,now=None,enabled_clouds=QR_PLATFORMS):
    vault=vault or CredentialVault.configured()
    timestamp=_now(now)
    with transaction(path) as conn:
        _purge_expired(conn,timestamp)
        row=_row(conn,owner,actor,session_hash,identity,timestamp)
        if row["cloud_name"] not in enabled_clouds:
            raise DistributionError("QR_DISABLED", "该平台扫码授权已关闭", 403)
        if row["status"] in {"creating","polling"}:
            if row["lease_until"]<=timestamp:
                conn.execute("UPDATE agent_qr_authorizations SET status='failed',error_code='QR_OPERATION_UNKNOWN',sealed_state=NULL,credential_key_version=NULL,lease_token=NULL,lease_until=NULL WHERE id=?",(identity,))
                row=_row(conn,owner,actor,session_hash,identity,timestamp)
            return _public(row,vault)
        if row["status"]!="waiting" or row["poll_after"]>timestamp:
            return _public(row,vault)
        lease=secrets.token_hex(24)
        conn.execute("UPDATE agent_qr_authorizations SET status='polling',lease_token=?,lease_until=?,updated_at=? WHERE id=?",(lease,timestamp+LEASE_SECONDS,timestamp,identity))
    return _remote(owner,actor,session_hash,identity,lease,secret,path,vault,factory,now,cloud=row["cloud_name"],creating=False)


def _remote(owner,actor,session_hash,identity,lease,secret,path,vault,factory,now,*,cloud,creating):
    client=None
    try:
        if creating:
            client=_factory(cloud,factory)
            state=client.create()
            result={"status":"waiting","state":state}
        else:
            from src.db.distribution import read_connection
            with read_connection(path) as conn:
                row=_row(conn,owner,actor,session_hash,identity,_now(now))
                state=decrypt_state(vault,row)
            client=_factory(cloud,factory,state)
            result=client.poll()
        if not isinstance(result,dict) or set(result)!={"status","state"} or result["status"] not in {"waiting","ready"}:
            raise DistributionError("QR_PROVIDER_INVALID", "授权响应无效，请重新获取二维码", 502)
        if result["status"]=="ready":
            value=result["state"]
            if not isinstance(value,dict) or set(value)!={"credential","subject","nickname","total_space_bytes","used_space_bytes"}:
                raise DistributionError("QR_PROVIDER_INVALID", "授权凭证无效", 502)
            accounts._credential(value["credential"],None)
            accounts._text(value["subject"],160)
            accounts._text(value["nickname"],320)
            if any(type(value[name]) is not int or not 0<=value[name]<=2**63-1 for name in ("total_space_bytes","used_space_bytes")):
                raise DistributionError("QR_PROVIDER_INVALID", "授权容量无效", 502)
        else:
            from src.clients.quark_qr_client import _text
            _text(result["state"].get("token"))
        sealed,version=_seal(vault,owner,identity,result["state"])
        error=None
    except Exception as exc:
        error=exc.code if isinstance(exc,DistributionError) and exc.code in {
            "QR_PROVIDER_INVALID","QR_PROVIDER_UNAVAILABLE","QR_PROVIDER_REJECTED","QR_COOKIE_INCOMPLETE",
            "QR_IDENTITY_UNAVAILABLE","CREDENTIAL_UNAVAILABLE","QR_STATE_INVALID"} else "QR_PROVIDER_UNAVAILABLE"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    timestamp=_now(now)
    with transaction(path) as conn:
        _purge_expired(conn,timestamp)
        row=_row(conn,owner,actor,session_hash,identity,timestamp)
        if row["status"] not in {"creating","polling"} or row["lease_token"]!=lease:
            return _public(row,vault)
        if row["lease_until"]<=timestamp:
            error="QR_OPERATION_UNKNOWN"
        if error:
            conn.execute("UPDATE agent_qr_authorizations SET status='failed',error_code=?,sealed_state=NULL,credential_key_version=NULL,lease_token=NULL,lease_until=NULL,updated_at=? WHERE id=?",(error,timestamp,identity))
        else:
            expires=timestamp+READY_SECONDS if result["status"]=="ready" else row["expires_at"]
            conn.execute("""UPDATE agent_qr_authorizations SET status=?,sealed_state=?,credential_key_version=?,
                lease_token=NULL,lease_until=NULL,poll_after=?,expires_at=?,updated_at=? WHERE id=?""",
                (result["status"],sealed,version,timestamp+2,expires,timestamp,identity))
        return _public(_row(conn,owner,actor,session_hash,identity,timestamp),vault)


def cancel_authorization(owner,actor,session_hash,identity,path=None,*,vault=None,now=None):
    timestamp=_now(now)
    with transaction(path) as conn:
        row=_row(conn,owner,actor,session_hash,identity,timestamp)
        if row["status"]!="completed":
            conn.execute("UPDATE agent_qr_authorizations SET status='cancelled',sealed_state=NULL,credential_key_version=NULL,lease_token=NULL,lease_until=NULL,updated_at=? WHERE id=?",(timestamp,identity))
        return _public(_row(conn,owner,actor,session_hash,identity,timestamp),vault)


def commit_authorization(owner,actor,session_hash,identity,confirmed,secret,path=None,*,vault=None,now=None,enabled_clouds=QR_PLATFORMS):
    if confirmed is not True:
        raise DistributionError("QR_CONFIRMATION_REQUIRED", "请确认扫码账号与授权用途后绑定")
    timestamp=_now(now)
    vault=vault or CredentialVault.configured()
    with transaction(path) as conn:
        _purge_expired(conn,timestamp)
        row=_row(conn,owner,actor,session_hash,identity,timestamp)
        cloud=row["cloud_name"]
        if cloud not in enabled_clouds:
            raise DistributionError("QR_DISABLED", "该平台扫码授权已关闭", 403)
        if row["status"]=="completed":
            return _public(row,vault)
        if row["status"]!="ready":
            raise DistributionError("QR_NOT_READY", "授权未完成或已过期，请重新获取二维码", 409)
        state=decrypt_state(vault,row)
        if conn.execute("SELECT 1 FROM cloud_accounts WHERE cloud_name=? AND provider_subject=?",(cloud,state["subject"])).fetchone():
            raise DistributionError("QR_ACCOUNT_ALREADY_BOUND", "该网盘账号已绑定，请使用原账号管理入口", 409)
        account=accounts.create_account(owner,{"cloud_name":cloud,"account_name":row["account_name"],
            "credential":state["credential"],"extra_data":None},actor,path,vault,
            request_key="qr_"+identity,request_secret=secret,conn=conn)
        conn.execute("""UPDATE cloud_accounts SET is_valid=1,invalid_reason='',username=?,provider_subject=?,
            total_space_bytes=?,used_space_bytes=?,left_space_bytes=?,last_keepalive_at=CURRENT_TIMESTAMP
            WHERE id=? AND tenant_id=?""",(state["nickname"],state["subject"],state["total_space_bytes"],state["used_space_bytes"],
            max(0,state["total_space_bytes"]-state["used_space_bytes"]),account["id"],owner))
        conn.execute("UPDATE agent_qr_authorizations SET status='completed',account_id=?,sealed_state=NULL,credential_key_version=NULL,updated_at=? WHERE id=?",(account["id"],timestamp,identity))
        accounts._audit(conn,actor,owner,"account.qr_bound",account["id"])
        return _public(_row(conn,owner,actor,session_hash,identity,timestamp),vault)

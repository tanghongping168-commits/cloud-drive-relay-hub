"""Quark QR protocol adapted from quarkdownloaderpro (MIT), see notices.

Fixed official endpoints only. Never return cookies or provider errors to UI.
"""
import logging
import re
import uuid
from urllib.parse import urlencode

import requests

from src.db.distribution import DistributionError
from src.services.credential_vault import private_cloud_operation

HOSTS = {"quark.cn", "uop.quark.cn", "pan.quark.cn", "drive.quark.cn", "drive-pc.quark.cn"}
# RFC 6265 cookie-name is an HTTP token, including punctuation such as '.',
# '+' and '$'. Values/domains and the aggregate header remain checked below.
COOKIE_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,80}")


def _invalid(reason):
    # Fixed local labels only: never log a provider response, Cookie or ticket.
    logging.getLogger(__name__).warning("Quark QR provider validation failed: %s", reason)
    raise DistributionError("QR_PROVIDER_INVALID", "网盘授权响应无效，请重新获取二维码", 502)


def qr_url(token):
    return "https://su.quark.cn/4_eMHBJ?" + urlencode({
        "token": token, "client_id": "532", "ssb": "weblogin", "uc_param_str": "",
        "uc_biz_str": "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0"})


def _text(value, maximum=2048):
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or not value.isascii() or any(ord(c)<33 or ord(c)>126 for c in value):
        _invalid("protocol_text")
    return value


def _subject(data):
    values=[]
    for key in ("user_id","uid"):
        if key not in data:
            continue
        value=data[key]
        if (not isinstance(value,(str,int)) or isinstance(value,bool) or not str(value).strip()
                or len(str(value).encode("utf-8"))>160 or any(ord(c)<33 or ord(c)==127 for c in str(value))):
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "未能确认网盘身份，未绑定账号", 409)
        values.append(str(value))
    if len(set(values))>1:
        raise DistributionError("QR_IDENTITY_UNAVAILABLE", "网盘身份响应冲突，未绑定账号", 409)
    return values[0] if values else None


class QuarkQRClient:
    cloud_name = "夸克网盘"
    cookie_hosts = HOSTS

    def __init__(self, state=None):
        self.session = requests.Session()
        self.session._pan_qr_auth = True
        self.session.trust_env = False
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
                                     "Accept": "application/json", "Referer": "https://pan.quark.cn/", "Origin": "https://pan.quark.cn"})
        self.token = None
        if state:
            self.token = _text(state.get("token"))
            for cookie in state.get("cookies", []):
                self._check_cookie(cookie)
                self.session.cookies.set(cookie["name"],cookie["value"],domain=cookie["domain"],path="/",secure=True)

    @classmethod
    def _check_cookie(cls,cookie):
        if not isinstance(cookie, dict) or set(cookie) != {"name","value","domain"}:
            _invalid("cookie_shape")
        if not isinstance(cookie["name"],str) or not COOKIE_NAME.fullmatch(cookie["name"]):
            _invalid("cookie_name")
        if not isinstance(cookie["domain"],str) or cookie["domain"].lstrip(".") not in cls.cookie_hosts:
            _invalid("cookie_domain")
        if (not isinstance(cookie["value"],str) or len(cookie["value"])>4096
                or not cookie["value"].isascii() or any(ord(c)<33 or ord(c)>126 or c==";" for c in cookie["value"])):
            _invalid("cookie_value")

    def state(self):
        cookies=[]
        for item in self.session.cookies:
            if item.domain.lstrip(".") not in self.cookie_hosts:
                continue
            cookie={"name":item.name,"value":item.value,"domain":item.domain}
            self._check_cookie(cookie)
            cookies.append(cookie)
        if len(cookies)>32 or sum(len(c["name"])+len(c["value"]) for c in cookies)>16384:
            _invalid("cookie_aggregate_size")
        return {"token":self.token,"cookies":cookies}

    def _credential(self):
        cookies={}
        for cookie in self.state()["cookies"]:
            name,value=cookie["name"],cookie["value"]
            if name in cookies and cookies[name]!=value:
                raise DistributionError("QR_COOKIE_INCOMPLETE", "授权 Cookie 冲突，请重新获取二维码", 409)
            cookies[name]=value
        if not cookies.get("__pus") or not cookies.get("__puus"):
            raise DistributionError("QR_COOKIE_INCOMPLETE", "授权凭证不完整，未绑定账号，请重试或使用手动添加", 409)
        return "; ".join(name+"="+value for name,value in sorted(cookies.items()))

    def _request(self, url, params=None, *, json_response=True):
        try:
            with private_cloud_operation():
                with self.session.get(url,params=params,timeout=(3.05,8),allow_redirects=False,stream=True) as response:
                    if response.status_code != 200:
                        raise ValueError()
                    if hasattr(self,"_issued_uid"):
                        for cookie in getattr(response,"cookies",()):
                            if cookie.name!="__uid" or cookie.domain.lstrip(".") not in self.cookie_hosts:
                                continue
                            self._check_cookie({"name":cookie.name,"value":cookie.value,"domain":cookie.domain})
                            uid=_subject({"uid":cookie.value})
                            if self._issued_uid is not None and self._issued_uid!=uid:
                                raise DistributionError("QR_IDENTITY_UNAVAILABLE", "网盘身份响应冲突，未绑定账号", 409)
                            self._issued_uid=uid
                    if not json_response:
                        return None
                    chunks=[];size=0
                    for chunk in response.iter_content(8192):
                        size+=len(chunk)
                        if size>262144:
                            raise ValueError()
                        chunks.append(chunk)
                    if json_response:
                        import json
                        value=json.loads(b"".join(chunks))
                        if not isinstance(value,dict):
                            raise ValueError()
                        return value
                    return None
        except (requests.RequestException,ValueError,TypeError,RecursionError):
            raise DistributionError("QR_PROVIDER_UNAVAILABLE", "网盘授权服务暂不可用，请重新获取二维码", 502) from None

    def create(self):
        data=self._request("https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin",{
            "client_id":"532","v":"1.2","request_id":str(uuid.uuid4())})
        try:
            if data.get("status") != 2000000:
                raise ValueError()
            self.token=_text(data["data"]["members"]["token"])
        except (KeyError,TypeError,ValueError):
            raise DistributionError("QR_PROVIDER_INVALID", "未能获取网盘登录二维码", 502) from None
        return self.state()

    def poll(self):
        data=self._request("https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken",{
            "client_id":"532","v":"1.2","token":_text(self.token),"request_id":str(uuid.uuid4())})
        members=data.get("data",{}).get("members",{}) if isinstance(data.get("data"),dict) else {}
        if not isinstance(members,dict):
            members={}
        ticket=members.get("service_ticket")
        logging.getLogger(__name__).info("Quark QR poll flags: waiting=%s success=%s ticket_present=%s",
            data.get("status")==50004001,data.get("status")==2000000,bool(ticket))
        if data.get("status")==2000000 and ticket:
            return self._exchange(_text(ticket))
        # Unknown errors are terminal, not infinite polling or presumed success.
        if data.get("status") == 50004001:
            return {"status":"waiting","state":self.state()}
        raise DistributionError("QR_PROVIDER_REJECTED", "扫码已失效或被拒绝，请重新获取二维码", 409)

    def _exchange(self, ticket):
        # Only an identity Cookie freshly issued by the official authenticated
        # flow can supply a missing web-profile UID. Never use a restored jar,
        # display name, mobilekps, auth Cookie hash or rotating __puus as identity.
        self._issued_uid=None
        exchange_info=self._request("https://pan.quark.cn/account/info",{"st":ticket,"lw":"scan"})
        steps=[("https://pan.quark.cn/list",None,False),
               ("https://drive-pc.quark.cn/1/clouddrive/file/sort",{"pr":"ucpro","fr":"pc","uc_param_str":"","pdir_fid":"0","_page":"1","_size":"1","_fetch_total":"1"},True),
               ("https://drive.quark.cn/1/clouddrive/member",{"pr":"ucpro","fr":"pc","uc_param_str":""},True)]
        for url,params,is_json in steps:
            if any(c.name=="__puus" and c.value for c in self.session.cookies):
                break
            self._request(url,params,json_response=is_json)
        self._credential()
        info=self._request("https://pan.quark.cn/account/info",{"fr":"pc","platform":"pc"})
        data=info.get("data")
        if not isinstance(data,dict) or not (info.get("success") is True or info.get("code")=="OK"):
            flags={"data_dict":isinstance(data,dict),"success_true":info.get("success") is True,
                   "code_ok":info.get("code")=="OK","status_200":info.get("status")==200,
                   "code_zero":type(info.get("code")) is int and info["code"]==0}
            logging.getLogger(__name__).warning("Quark QR identity verification failed: envelope flags %s",flags)
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "未能确认网盘身份，未绑定账号", 409)
        subject=_subject(data)
        nickname=data.get("nickname") or data.get("username")
        exchange_data=exchange_info.get("data")
        if isinstance(exchange_data,dict) and (exchange_info.get("success") is True or exchange_info.get("code")=="OK"):
            exchange_subject=_subject(exchange_data)
            if subject is not None and exchange_subject is not None and subject!=exchange_subject:
                raise DistributionError("QR_IDENTITY_UNAVAILABLE", "网盘身份响应冲突，未绑定账号", 409)
            subject=subject if subject is not None else exchange_subject
        if not isinstance(nickname,str) or not nickname.strip() or len(nickname.encode("utf-8"))>320:
            # Only fixed field labels and Python type names, never field values.
            shape={key:type(data.get(key)).__name__ for key in ("user_id","uid","uc_uid","uid_str","member_id","nickname","username","user_info","user","kps","mobilekps")}
            logging.getLogger(__name__).warning("Quark QR identity verification failed: field types %s",shape)
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "未能确认网盘身份，未绑定账号", 409)
        member=self._request("https://drive.quark.cn/1/clouddrive/member",{"pr":"ucpro","fr":"pc"})
        quota=member.get("data")
        if (not isinstance(quota,dict) or type(member.get("status")) is not int or member["status"]!=200
                or "code" in member and (type(member["code"]) is not int or member["code"]!=0)):
            logging.getLogger(__name__).warning("Quark QR identity verification failed: quota envelope")
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "网盘账号验证未通过，未绑定账号", 409)
        total=quota.get("total_capacity",quota.get("secret_total_capacity",0))
        used=quota.get("use_capacity",0)
        if any(type(value) is not int or not 0<=value<=2**63-1 for value in (total,used)):
            _invalid("quota_capacity_type")
        if subject is not None and self._issued_uid is not None and subject!=self._issued_uid:
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "网盘身份响应冲突，未绑定账号", 409)
        subject=subject if subject is not None else self._issued_uid
        if subject is None:
            logging.getLogger(__name__).warning("Quark QR identity verification failed: missing authoritative UID")
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "未能确认网盘唯一身份，未绑定账号", 409)
        # Verification requests may rotate cookies; seal only their final validated values.
        return {"status":"ready","state":{"credential":self._credential(),"subject":str(subject),"nickname":nickname.strip(),
            "total_space_bytes":total,"used_space_bytes":used}}

    def close(self):
        self.session.close()

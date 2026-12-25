"""UC web authorization using the fixed endpoints from its public login page."""
import logging
import time
from urllib.parse import urlencode

from src.clients.quark_qr_client import QuarkQRClient, _subject, _text
from src.db.distribution import DistributionError


CAS = "https://api.open.uc.cn/cas/ajax/"
PROFILE = "https://drive.uc.cn/account/info"
MEMBER = "https://pc-api.uc.cn/1/clouddrive/member"
LOGIN_ENDPOINTS = frozenset({CAS + "getTokenForQrcodeLogin", CAS + "getServiceTicketByQrcodeToken", PROFILE, MEMBER})


def qr_url(token):
    return "https://su.uc.cn/1_n0ZCv?" + urlencode({
        "uc_param_str": "dsdnfrpfbivesscpgimibtbmnijblauputogpintnwktprchmt",
        "token": _text(token), "client_id": "381", "uc_biz_str": "S:custom|C:titlebar_fix"})


class UcQRClient(QuarkQRClient):
    cloud_name = "UC网盘"
    cookie_hosts = frozenset({"uc.cn", "open.uc.cn", "api.open.uc.cn", "drive.uc.cn", "pc-api.uc.cn"})

    def __init__(self, state=None):
        super().__init__(state)
        self.session._pan_uc_qr_auth = True
        self.session._pan_qr_auth = False

    def _request(self, url, params=None, *, json_response=True):
        if url not in LOGIN_ENDPOINTS:
            raise DistributionError("QR_PROVIDER_INVALID", "UC授权地址无效", 502)
        origin = "https://broccoli.uc.cn" if url.startswith(CAS) else "https://drive.uc.cn"
        self.session.headers.update({"Origin": origin, "Referer": origin + "/"})
        return super()._request(url, params, json_response=json_response)

    def _cas(self, endpoint, **params):
        return self._request(CAS + endpoint, {"client_id": "381", "v": "1.2",
            "request_id": str(int(time.time() * 1000)), **params})

    def create(self):
        response = self._cas("getTokenForQrcodeLogin")
        if response.get("status") == 2000000:
            try:
                self.token = _text(response["data"]["members"]["token"])
                return self.state()
            except (KeyError, TypeError):
                pass
        raise DistributionError("QR_PROVIDER_INVALID", "未能获取UC登录二维码", 502)

    def poll(self):
        response = self._cas("getServiceTicketByQrcodeToken", token=_text(self.token))
        status = response.get("status")
        if status == 50004001:
            return {"status": "waiting", "state": self.state()}
        if status == 2000000:
            try:
                ticket = _text(response["data"]["members"]["service_ticket"])
            except (KeyError, TypeError):
                raise DistributionError("QR_PROVIDER_INVALID", "UC授权票据格式无效", 502) from None
            return self._exchange(ticket)
        raise DistributionError("QR_PROVIDER_REJECTED", "UC授权已失效或被拒绝", 409)

    def _credential(self):
        cookies = {}
        for entry in self.state()["cookies"]:
            if entry["domain"].lstrip(".") not in {"uc.cn", "drive.uc.cn", "pc-api.uc.cn"}:
                continue
            name, value = entry["name"], entry["value"]
            if name in cookies and cookies[name] != value:
                raise DistributionError("QR_COOKIE_INCOMPLETE", "UC授权凭证冲突", 409)
            cookies[name] = value
        credential = "; ".join(name + "=" + value for name, value in sorted(cookies.items()))
        if not credential or len(credential) > 16384:
            raise DistributionError("QR_COOKIE_INCOMPLETE", "UC授权凭证不完整", 409)
        return credential

    def _exchange(self, ticket):
        # The CAS frame hands the drive page only the ticket. Do not let
        # cookies from the QR creation or polling session identify the drive account.
        self.session.cookies.clear()
        exchanged = self._request(PROFILE, {"st": ticket})
        exchanged_identity = exchanged.get("data")
        if exchanged.get("success") is not True or not isinstance(exchanged_identity, dict):
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "UC未能交换登录票据", 409)
        profile = self._request(PROFILE)
        identity = profile.get("data")
        if profile.get("success") is not True or not isinstance(identity, dict):
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "UC未确认登录账号", 409)
        # The authenticated drive profile supplies the same identifier as the
        # regular UC client. The login cookie __uid is not a drive identity.
        subject = _subject(identity)
        exchange_subject = _subject(exchanged_identity)
        if subject is None or (exchange_subject is not None and exchange_subject != subject):
            logging.getLogger(__name__).warning(
                "UC QR drive identity check failed; profile_id_present=%s, exchange_id_present=%s",
                subject is not None, exchange_subject is not None)
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "UC未确认唯一账号身份", 409)
        nickname = identity.get("nickname") or identity.get("username")
        if not isinstance(nickname, str) or not nickname.strip():
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "UC没有返回账号昵称", 409)
        membership = self._request(MEMBER, {"pr": "UCBrowser", "fr": "pc"})
        quota = membership.get("data")
        if (type(membership.get("status")) is not int or membership["status"] != 200
                or "code" in membership and (type(membership["code"]) is not int or membership["code"] != 0)
                or not isinstance(quota, dict)):
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "UC容量验证未通过", 409)
        total = quota.get("total_capacity", quota.get("secret_total_capacity"))
        used = quota.get("use_capacity", quota.get("secret_use_capacity"))
        if any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in (total, used)):
            raise DistributionError("QR_PROVIDER_INVALID", "UC容量数据无效", 502)
        return {"status": "ready", "state": {"credential": self._credential(), "subject": subject,
            "nickname": nickname.strip(), "total_space_bytes": total, "used_space_bytes": used}}

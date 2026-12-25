"""Aliyun web QR login using its fixed passport and drive account endpoints."""
import base64
import json
import logging
from urllib.parse import urlsplit

import requests

from src.clients.aliyun_client import TOKEN_ENDPOINT
from src.clients.quark_qr_client import QuarkQRClient, _subject, _text
from src.db.distribution import DistributionError
from src.services.credential_vault import private_cloud_operation


GENERATE = "https://passport.aliyundrive.com/newlogin/qrcode/generate.do"
QUERY = "https://passport.aliyundrive.com/newlogin/qrcode/query.do"
# The official web application's current PDS API endpoint.
TOKEN = TOKEN_ENDPOINT
PROFILE = "https://user.aliyundrive.com/v2/user/get"
QUOTA = "https://api.aliyundrive.com/adrive/v1/user/driveCapacityDetails"
LOGIN_ENDPOINTS = {GENERATE: "GET", QUERY: "POST", TOKEN: "POST", PROFILE: "POST", QUOTA: "POST"}
AUTH_STAGES = {GENERATE: "generate", QUERY: "poll", TOKEN: "token", PROFILE: "profile", QUOTA: "quota"}


def qr_url(value):
    value = _text(value)
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or parsed.netloc != "passport.aliyundrive.com"
            or parsed.path != "/qrcodeCheck.htm" or not parsed.query or parsed.fragment):
        raise DistributionError("QR_PROVIDER_INVALID", "阿里网盘二维码地址无效", 502)
    return value


class AliyunQRClient(QuarkQRClient):
    cloud_name = "阿里云盘"
    cookie_hosts = frozenset({"aliyundrive.com", "passport.aliyundrive.com"})

    def __init__(self, state=None):
        super().__init__(state)
        self.session._pan_qr_auth = False
        self.session._pan_aliyun_qr_auth = True
        self.session.headers.update({"Origin": "https://www.alipan.com", "Referer": "https://www.alipan.com/",
                                     "X-Requested-With": "XMLHttpRequest"})
        self.ck, self.timestamp = None, None
        if state:
            qr_url(self.token)
            self.ck = _text(state.get("ck"))
            self.timestamp = state.get("t")
            if type(self.timestamp) is not int or not 0 < self.timestamp < 2**63:
                raise DistributionError("QR_STATE_INVALID", "阿里网盘授权状态无效", 409)

    def state(self):
        return {**super().state(), "ck": self.ck, "t": self.timestamp}

    def _request(self, url, *, params=None, form=None, body=None):
        if url not in LOGIN_ENDPOINTS:
            raise DistributionError("QR_PROVIDER_INVALID", "阿里网盘授权地址无效", 502)
        http_status, provider_error = None, "none"
        try:
            with private_cloud_operation():
                with self.session.request(LOGIN_ENDPOINTS[url], url, params=params, data=form, json=body,
                        timeout=(3.05, 8), allow_redirects=False, verify=True, stream=True) as response:
                    http_status = response.status_code
                    chunks, size = [], 0
                    for chunk in response.iter_content(8192):
                        size += len(chunk)
                        if size > 262144:
                            raise ValueError()
                        chunks.append(chunk)
                    value = json.loads(b"".join(chunks))
                    if not isinstance(value, dict):
                        raise ValueError()
                    if http_status != 200:
                        known = {"InvalidParameter.RefreshToken", "RefreshTokenExpired", "InvalidParameter.GrantType", "InvalidParameter"}
                        code = value.get("code")
                        provider_error = code if isinstance(code, str) and code in known else "unrecognized"
                        raise ValueError()
                    return value
        except (requests.RequestException, ValueError, TypeError, RecursionError) as error:
            logging.getLogger(__name__).warning("Aliyun QR request failed; stage=%s, error_type=%s, http=%s, provider_error=%s",
                AUTH_STAGES[url], type(error).__name__, http_status, provider_error)
            raise DistributionError("QR_PROVIDER_UNAVAILABLE", "阿里网盘授权服务暂不可用", 502) from None

    def _passport(self, url, **options):
        response = self._request(url, **options)
        content = response.get("content")
        if not isinstance(content, dict) or content.get("success") is not True or not isinstance(content.get("data"), dict):
            raise DistributionError("QR_PROVIDER_REJECTED", "阿里网盘未接受此次授权请求", 409)
        return content["data"]

    def create(self):
        data = self._passport(GENERATE, params={"appName": "aliyun_drive", "fromSite": 52})
        self.token = qr_url(data.get("codeContent"))
        self.ck = _text(data.get("ck"))
        self.timestamp = data.get("t")
        if type(self.timestamp) is not int or not 0 < self.timestamp < 2**63:
            raise DistributionError("QR_PROVIDER_INVALID", "阿里网盘二维码状态无效", 502)
        return self.state()

    def poll(self):
        data = self._passport(QUERY, form={"appName": "aliyun_drive", "fromSite": 52,
                                         "ck": _text(self.ck), "t": self.timestamp})
        status = data.get("qrCodeStatus")
        if not isinstance(status, str):
            raise DistributionError("QR_PROVIDER_INVALID", "阿里网盘扫码状态无效", 502)
        if status in {"NEW", "SCANED", "SCANNED"}:
            return {"status": "waiting", "state": self.state()}
        if status != "CONFIRMED":
            raise DistributionError("QR_PROVIDER_REJECTED", "阿里网盘授权已过期或被取消", 409)
        try:
            encoded = _text(data.get("bizExt"), 65536)
            raw = base64.b64decode(encoded, validate=True)
            # Passport also emits GB18030 JSON containing the scanned user's name.
            # Fall back only for a UTF-8 decoding failure; JSON remains strict.
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("gb18030")
            login = json.loads(text)
            refresh = _text(login["pds_login_result"]["refreshToken"], 16384)
        except (ValueError, TypeError, KeyError, RecursionError):
            logging.getLogger(__name__).warning("Aliyun QR confirmed ticket decoding failed")
            raise DistributionError("QR_PROVIDER_INVALID", "阿里网盘登录票据格式无效", 502) from None
        return self._exchange(refresh)

    def _exchange(self, refresh):
        self.session.cookies.clear()
        exchanged = self._request(TOKEN, body={"refresh_token": refresh, "grant_type": "refresh_token"})
        access = _text(exchanged.get("access_token"), 16384)
        credential = _text(exchanged.get("refresh_token"), 16384)
        subject = _subject(exchanged)
        self.session.headers["Authorization"] = "Bearer " + access
        profile = self._request(PROFILE, body={})
        if (exchanged.get("code") or profile.get("code") or subject is None
                or _subject(profile) != subject):
            logging.getLogger(__name__).warning("Aliyun QR drive identity verification failed")
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "阿里网盘账号身份核对失败", 409)
        nickname = profile.get("display_name") or profile.get("nick_name") or profile.get("user_name")
        if not isinstance(nickname, str) or not nickname.strip():
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "阿里网盘未返回账号昵称", 409)
        quota = self._request(QUOTA, body={})
        total, used = quota.get("drive_total_size"), quota.get("drive_used_size")
        if quota.get("code") or any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in (total, used)):
            logging.getLogger(__name__).warning(
                "Aliyun QR quota verification failed; total_present=%s, used_present=%s, provider_error=%s",
                "drive_total_size" in quota, "drive_used_size" in quota, bool(quota.get("code")))
            raise DistributionError("QR_IDENTITY_UNAVAILABLE", "阿里网盘容量核对失败", 409)
        return {"status": "ready", "state": {"credential": credential, "subject": subject,
            "nickname": nickname.strip(), "total_space_bytes": total, "used_space_bytes": used}}

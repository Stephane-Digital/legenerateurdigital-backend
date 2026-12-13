"""C2 C.1: TEST-only signed R2 transport for the isolated hosted runtime."""
from dataclasses import dataclass, field
import http.client
import io
import ipaddress
import re
import socket
import ssl
import threading
from urllib.parse import urlsplit

import preprod_bootstrap as boot

BUCKET = "lgd-business-assets-test"
MODE = "business-storage-test-v1"
HOST = "lgd-trial-shield-backend-test.onrender.com"
KEYS = ("LGD_PREPROD_R2_MODE", "LGD_PREPROD_R2_ENDPOINT",
        "LGD_PREPROD_R2_ACCESS", "LGD_PREPROD_R2_SECRET")
KEY_PATTERN = re.compile(r"business/[a-f0-9]{64}/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}")
MAX_BYTES = 10 * 1024 * 1024
_gate = threading.local()


@dataclass(frozen=True)
class StorageConfig:
    host: str = field(repr=False)
    access: str = field(repr=False)
    secret: str = field(repr=False)


def load_config(env):
    # Reuse the exact Render identity and blocked provider checks. Never accept
    # the general production R2/AWS variables, even when the new mode is off.
    boot.load_config(env)
    if env.get("LGD_PREPROD_RUNTIME") != "business-v1" or env.get("LGD_PREPROD_SCHEMA_INIT") != "off":
        raise boot.PreprodRejected("TEST storage requires locked business runtime")
    if any(v and k.startswith("LGD_PREPROD_R2_") and k not in KEYS for k,v in env.items()):
        raise boot.PreprodRejected("Unexpected TEST storage setting")
    mode = env.get(KEYS[0], "off")
    if mode == "off":
        if any(env.get(k) for k in KEYS[1:]):
            raise boot.PreprodRejected("TEST storage secrets supplied while disabled")
        return None
    if mode != MODE or env.get("RENDER_EXTERNAL_HOSTNAME") != HOST:
        raise boot.PreprodRejected("TEST storage mode or service refused")
    if any(env.get("LGD_PREPROD_"+k,"off") != "off" for k in ("B2","B3","B4","B5","B6")):
        raise boot.PreprodRejected("TEST storage requires exclusive mode")
    raw = env.get(KEYS[1],"")
    access,secret = env.get(KEYS[2],""),env.get(KEYS[3],"")
    try:
        p = urlsplit(raw)
        if (p.scheme != "https" or not re.fullmatch(r"[a-f0-9]{32}\.eu\.r2\.cloudflarestorage\.com", p.netloc)
                or p.path not in ("","/") or p.query or p.fragment
                or raw not in ("https://"+p.netloc,"https://"+p.netloc+"/")):
            raise ValueError()
        if not re.fullmatch(r"[A-Za-z0-9]{32}",access) or not re.fullmatch(r"[A-Za-z0-9]{64}",secret):
            raise ValueError()
        if secret in (env.get("LGD_PREPROD_JWT_SECRET"),env.get("LGD_PREPROD_ACCESS_KEY"),
                      env.get("LGD_PREPROD_ADMIN_KEY"),env.get("LGD_PREPROD_HMAC_SECRET")):
            raise ValueError()
        return StorageConfig(p.netloc,access,secret)
    except (ValueError,TypeError):
        raise boot.PreprodRejected("TEST storage configuration rejected") from None


def permits(event,args):
    # Only the current synchronous transport's exact DNS query and socket.
    if event == "socket.getaddrinfo":
        expected = getattr(_gate,"dns",None)
        return expected is not None and args[:2] == (expected,443)
    if event == "socket.connect" and len(args) == 2:
        sock = getattr(_gate,"sock",None)
        return sock is not None and args[0] is sock and args[1] == getattr(_gate,"target",None)
    return False


def _connect(host,address,timeout,source_address=None):
    if address != (host,443) or source_address is not None:
        raise PermissionError("TEST R2 destination refused")
    _gate.dns = host
    try:
        candidates = socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)
    finally:
        _gate.dns = None
    for family,kind,proto,_,target in candidates[:4]:
        addr=ipaddress.ip_address(target[0])
        if (family not in (socket.AF_INET,socket.AF_INET6) or target[1] != 443
                or not addr.is_global or addr.is_reserved or addr.is_multicast
                or getattr(addr,"ipv4_mapped",None) is not None):
            continue
        sock=socket.socket(family,kind,proto)
        sock.settimeout(timeout)
        _gate.sock,_gate.target=sock,target
        try:
            sock.connect(target)
            return sock
        except OSError:
            sock.close()
        finally:
            _gate.sock=_gate.target=None
    raise OSError("TEST R2 connection unavailable")


class ConditionalConflict(RuntimeError):
    """Fixed R2 conditional-write rejection, no provider body or credentials."""


class TestStorage:
    """Four S3 operations only, exact TEST path, TLS, no redirect or proxy."""
    def __init__(self, config):
        if (not re.fullmatch(r"[a-f0-9]{32}\.eu\.r2\.cloudflarestorage\.com",config.host)
                or not re.fullmatch(r"[A-Za-z0-9]{32}",config.access)
                or not re.fullmatch(r"[A-Za-z0-9]{64}",config.secret)):
            raise ValueError("Invalid TEST storage config")
        self.config=config

    def _request(self, method, bucket, key, payload=b""):
        if bucket != BUCKET or not isinstance(key,str) or not KEY_PATTERN.fullmatch(key):
            raise ValueError("Invalid TEST storage target")
        if method not in ("PUT","GET","HEAD","DELETE"):
            raise ValueError("Invalid TEST storage operation")
        if not isinstance(payload,bytes) or len(payload)>MAX_BYTES or (method=="PUT") != bool(payload):
            raise ValueError("Invalid TEST storage payload")
        from botocore.awsrequest import AWSRequest
        from botocore.auth import S3SigV4Auth
        from botocore.credentials import Credentials
        host=self.config.host
        path="/"+BUCKET+"/"+key
        headers={"Host":host}
        if method=="PUT":
            headers.update({"Content-Type":"application/octet-stream","Content-Length":str(len(payload)), "If-None-Match":"*"})
        request=AWSRequest(method=method,url="https://"+host+path,data=payload,headers=headers)
        S3SigV4Auth(Credentials(self.config.access,self.config.secret),"s3","auto").add_auth(request)
        connection=http.client.HTTPSConnection(host,443,timeout=10,context=ssl.create_default_context())
        connection._create_connection=lambda address,timeout,source_address=None: _connect(host,address,timeout,source_address)
        try:
            connection.request(method,path,body=payload if method=="PUT" else None,headers=dict(request.headers.items()))
            response=connection.getresponse()
            expected={"PUT":(200,),"GET":(200,),"HEAD":(200,404),"DELETE":(200,204)}[method]
            if method=="PUT" and response.status==412:
                raise ConditionalConflict("TEST R2 conditional write refused")
            if response.status not in expected:
                raise RuntimeError("TEST R2 operation rejected")
            if method=="GET":
                data=response.read(MAX_BYTES+1)
                if len(data)>MAX_BYTES:
                    raise RuntimeError("TEST R2 response too large")
                return data
            return response.status
        finally:
            connection.close()

    def put_object(self, *, Bucket, Key, Body, ContentType):
        if ContentType != "application/octet-stream":
            raise ValueError("Unsupported TEST content type")
        self._request("PUT",Bucket,Key,Body)

    def get_object(self, *, Bucket, Key):
        return {"Body":io.BytesIO(self._request("GET",Bucket,Key))}

    def delete_object(self, *, Bucket, Key):
        self._request("DELETE",Bucket,Key)
        if self._request("HEAD",Bucket,Key)!=404:
            raise RuntimeError("TEST deletion not verified")

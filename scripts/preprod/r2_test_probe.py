"""B7.3 C.1 — operator-only R2 sandbox diagnostic; no database or app startup.

Run locally in an isolated Python environment. No existing environment
credentials are read. Only a fixed TEST bucket and fresh diagnostic keys.
Never run with production credentials. No provider calls from CI.
"""
from dataclasses import dataclass, field
import hashlib
import hmac
import re
import secrets
from uuid import uuid4
from getpass import getpass
from urllib.parse import urlsplit

TEST_BUCKET = "lgd-business-assets-test"
CONFIRMATION = "LGD R2 TEST ONLY"


@dataclass(frozen=True)
class TestConfig:
    endpoint: str
    bucket: str
    access: str = field(repr=False)
    secret: str = field(repr=False)


def config(endpoint, bucket, access, secret, confirmation):
    if confirmation != CONFIRMATION or bucket != TEST_BUCKET:
        raise ValueError("TEST bucket confirmation required")
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "https"
            or not re.fullmatch(r"[a-f0-9]{32}\.eu\.r2\.cloudflarestorage\.com", parsed.netloc)
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("EU R2 endpoint required")
    if not re.fullmatch(r"[A-Za-z0-9]{32}", access) or not re.fullmatch(r"[A-Za-z0-9]{64}", secret):
        raise ValueError("Invalid R2 credential format")
    return TestConfig(endpoint.rstrip("/"), bucket, access, secret)


def new_client(c):
    # Revalidate even if a caller constructed the dataclass directly.
    c = config(c.endpoint, c.bucket, c.access, c.secret, CONFIRMATION)
    import boto3
    from botocore.config import Config
    return boto3.session.Session(
        aws_access_key_id=c.access, aws_secret_access_key=c.secret,
        region_name="auto"
    ).client("s3", endpoint_url=c.endpoint, verify=True,
             config=Config(signature_version="s3v4", connect_timeout=5,
                           read_timeout=15, retries={"total_max_attempts":2},
                           proxies={}, s3={"addressing_style":"path"}))


def run_probe(c, factory=new_client, *, report=lambda message: None):
    """Write two synthetic blobs, reopen clients, check integrity, remove only own keys.

    No listing or request against any production bucket, even a negative test.
    Account token scope must be independently reviewed in Cloudflare.
    """
    from botocore.exceptions import ClientError
    c = config(c.endpoint, c.bucket, c.access, c.secret, CONFIRMATION)
    run_id = str(uuid4())
    keys = [f"_diagnostics/b73c/{run_id}/a", f"_diagnostics/b73c/{run_id}/b"]
    payloads = [secrets.token_bytes(128), secrets.token_bytes(256)]
    attempted = []
    first = factory(c)
    try:
        # Never overwrite an existing diagnostic key. An unexpected error is
        # not treated as absence.
        for key in keys:
            try:
                first.head_object(Bucket=TEST_BUCKET, Key=key)
            except ClientError as exc:
                if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 404:
                    raise
            else:
                raise RuntimeError("Unexpected existing diagnostic key")
        for key,payload in zip(keys,payloads):
            attempted.append(key)
            first.put_object(Bucket=TEST_BUCKET, Key=key, Body=payload,
                             ContentType="application/octet-stream")
        report("write=ok objects=2")
        first.close()
        first = None
        second = factory(c)
        try:
            for key,payload in zip(keys,payloads):
                body=second.get_object(Bucket=TEST_BUCKET, Key=key)["Body"]
                try:
                    data=body.read(len(payload)+1)
                finally:
                    body.close()
                if len(data)!=len(payload) or not hmac.compare_digest(
                    hashlib.sha256(data).digest(), hashlib.sha256(payload).digest()
                ):
                    raise RuntimeError("Integrity verification failed")
            report("fresh_client=ok read=ok sha256=ok")
        finally:
            second.close()
    finally:
        if first is not None:
            first.close()
        if attempted:
            cleanup = factory(c)
            failed = False
            try:
                for key in attempted:
                    try:
                        cleanup.delete_object(Bucket=TEST_BUCKET, Key=key)
                        try:
                            cleanup.head_object(Bucket=TEST_BUCKET, Key=key)
                        except ClientError as exc:
                            if exc.response.get("ResponseMetadata",{}).get("HTTPStatusCode") != 404:
                                raise
                        else:
                            raise RuntimeError("Diagnostic object remains")
                    except Exception:
                        failed = True
                if failed:
                    raise RuntimeError("Diagnostic cleanup failed")
                report("delete=ok absence=ok")
            finally:
                cleanup.close()
    return True


def main():
    print("LGD R2 sandbox diagnostic. No production request. No database.")
    print("Bucket fixed:", TEST_BUCKET)
    print("Use only a new Object Read & Write token scoped to this bucket.")
    try:
        confirmation = input("Type LGD R2 TEST ONLY to confirm token scope: ").strip()
        if confirmation != CONFIRMATION:
            raise ValueError("TEST confirmation required")
        endpoint = input("EU S3 endpoint: ").strip()
        access = getpass("TEST Access Key ID (hidden): ").strip()
        secret = getpass("TEST Secret Access Key (hidden): ").strip()
        c = config(endpoint, TEST_BUCKET, access, secret, confirmation)
        run_probe(c, report=lambda message: print("LGD_R2_TEST",message,flush=True))
    except (Exception, KeyboardInterrupt) as exc:
        # Provider messages can contain endpoint/account details. Do not log them.
        print("LGD_R2_TEST FAILED",type(exc).__name__)
        print("If an upload was attempted, inspect only the TEST bucket _diagnostics/b73c/ for leftovers.")
        return 1
    print("LGD_R2_TEST SUCCESS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

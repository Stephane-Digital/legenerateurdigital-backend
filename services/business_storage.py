"""Private EU R2 storage. No network activity at import time."""
import os
import re
import hashlib
import secrets
from uuid import UUID, uuid4

from urllib.parse import urlsplit


def _client():
    import boto3
    from botocore.config import Config

    names = ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT_URL", "R2_BUCKET_NAME")
    values = [os.environ.get(name, "").strip() for name in names]
    if not all(values):
        raise RuntimeError("R2 configuration incomplete")
    access, secret, endpoint, bucket = values
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "https" or not re.fullmatch(r"[a-f0-9]{32}\.eu\.r2\.cloudflarestorage\.com", parsed.netloc)
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise RuntimeError("R2 EU endpoint required")
    if bucket != "lgd-business-assets":
        raise RuntimeError("Unexpected R2 bucket")
    return boto3.client("s3", endpoint_url=endpoint, region_name="auto",
                        aws_access_key_id=access, aws_secret_access_key=secret,
                        config=Config(signature_version="s3v4", connect_timeout=5,
                                      read_timeout=15, retries={"total_max_attempts": 2},
                                      s3={"addressing_style": "path"})), bucket


def asset_key(owner_id, asset_id):
    """Owner must come from authenticated server identity, never request input."""
    owner = str(owner_id)
    if not owner or len(owner) > 256:
        raise ValueError("Invalid owner")
    scope = hashlib.sha256(owner.encode("utf-8")).hexdigest()
    return f"business/{scope}/{UUID(str(asset_id))}"


def storage_probe():
    """Explicit operator-only smoke test; never touches existing business files."""
    client, bucket = _client()
    key = f"_diagnostics/{uuid4()}"
    payload = secrets.token_bytes(32)
    try:
        client.put_object(Bucket=bucket, Key=key, Body=payload,
                          ContentType="application/octet-stream")
        response = client.get_object(Bucket=bucket, Key=key)
        body = response["Body"]
        try:
            if body.read(33) != payload:
                raise RuntimeError("R2 read verification failed")
        finally:
            body.close()
    finally:
        client.delete_object(Bucket=bucket, Key=key)
    from botocore.exceptions import ClientError
    try:
        client.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            return True
        raise
    raise RuntimeError("R2 deletion verification failed")


if __name__ == "__main__":
    try:
        storage_probe()
    except Exception as exc:
        print("LGD_R2_PROBE FAILED", type(exc).__name__)
        raise SystemExit(1) from None
    print("LGD_R2_PROBE OK write=ok read=ok delete=ok")

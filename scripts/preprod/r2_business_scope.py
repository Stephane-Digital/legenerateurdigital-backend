"""B7.3 C.2: bounded adapter for a disposable TEST integration, never runtime."""
import io
import re
from uuid import uuid4
from scripts.preprod.r2_test_probe import TEST_BUCKET

KEY = re.compile(r"business/[a-f0-9]{64}/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}")
MAX_BYTES = 4096


def absent(client, key):
    from botocore.exceptions import ClientError
    try:
        client.head_object(Bucket=TEST_BUCKET, Key=key)
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            return True
        raise
    return False


class ScopedStorage:
    """Only keys allocated by this run; never list, touch or address other buckets."""
    def __init__(self, factory):
        self.factory = factory
        self.prefix = "_diagnostics/b73c2/" + str(uuid4()) + "/"
        self.attempted = set()
        self.calls = 0

    def _key(self, bucket, key):
        if bucket != TEST_BUCKET or not isinstance(key, str) or not KEY.fullmatch(key):
            raise ValueError("Invalid TEST storage target")
        return self.prefix + key

    def put_object(self, *, Bucket, Key, Body, ContentType):
        key = self._key(Bucket, Key)
        if not isinstance(Body, bytes) or not 0 < len(Body) <= MAX_BYTES or key in self.attempted:
            raise ValueError("Invalid synthetic upload")
        client = self.factory()
        try:
            if not absent(client, key):
                raise RuntimeError("Unexpected existing diagnostic object")
            self.attempted.add(key)
            self.calls += 1
            client.put_object(Bucket=TEST_BUCKET, Key=key, Body=Body, ContentType=ContentType)
        finally:
            client.close()

    def get_object(self, *, Bucket, Key):
        key = self._key(Bucket, Key)
        if key not in self.attempted:
            raise ValueError("Unknown diagnostic object")
        client = self.factory()
        try:
            self.calls += 1
            body = client.get_object(Bucket=TEST_BUCKET, Key=key)["Body"]
            try:
                payload = body.read(MAX_BYTES + 1)
            finally:
                body.close()
            if len(payload) > MAX_BYTES:
                raise RuntimeError("Unexpected diagnostic size")
            return {"Body": io.BytesIO(payload)}
        finally:
            client.close()

    def delete_object(self, *, Bucket, Key):
        key = self._key(Bucket, Key)
        if key not in self.attempted:
            raise ValueError("Unknown diagnostic object")
        client = self.factory()
        try:
            self.calls += 1
            client.delete_object(Bucket=TEST_BUCKET, Key=key)
            if not absent(client, key):
                raise RuntimeError("Diagnostic object remains")
            self.attempted.remove(key)
        finally:
            client.close()

    def cleanup(self):
        failed = False
        for key in sorted(self.attempted):
            client = None
            try:
                client = self.factory()
                client.delete_object(Bucket=TEST_BUCKET, Key=key)
                if not absent(client, key):
                    raise RuntimeError("Diagnostic object remains")
                self.attempted.remove(key)
            except Exception:
                failed = True
            finally:
                if client is not None:
                    client.close()
        if failed:
            raise RuntimeError("TEST object cleanup incomplete")

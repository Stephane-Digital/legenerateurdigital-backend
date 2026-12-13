import io
import unittest
from unittest.mock import Mock
from botocore.exceptions import ClientError
from scripts.preprod.r2_business_scope import ScopedStorage, TEST_BUCKET

KEY="business/"+"a"*64+"/12345678-1234-1234-1234-123456789abc"


class MemoryProvider:
    def __init__(self):
        self.objects={}
        self.clients=0
        self.fail_put=False
    def factory(self):
        self.clients+=1
        return self
    def head_object(self, *, Bucket, Key):
        assert Bucket==TEST_BUCKET and Key.startswith("_diagnostics/b73c2/")
        if Key not in self.objects:
            raise ClientError({"ResponseMetadata":{"HTTPStatusCode":404},"Error":{"Code":"404"}},"HeadObject")
        return {}
    def put_object(self, *, Bucket, Key, Body, ContentType):
        assert Bucket==TEST_BUCKET and Key.startswith("_diagnostics/b73c2/")
        self.objects[Key]=Body
        if self.fail_put:
            raise RuntimeError("uncertain write")
    def get_object(self, *, Bucket, Key):
        assert Bucket==TEST_BUCKET and Key.startswith("_diagnostics/b73c2/")
        return {"Body":io.BytesIO(self.objects[Key])}
    def delete_object(self, *, Bucket, Key):
        assert Bucket==TEST_BUCKET and Key.startswith("_diagnostics/b73c2/")
        self.objects.pop(Key,None)
    def close(self):
        pass


class ScopedStorageTests(unittest.TestCase):
    def test_refuse_wrong_bucket_key_and_unknown_objects_before_client(self):
        f=Mock()
        s=ScopedStorage(f)
        for bucket,key in (("lgd-business-assets",KEY),(TEST_BUCKET,"../x"),(TEST_BUCKET,KEY)):
            with self.assertRaises(ValueError):
                s.get_object(Bucket=bucket,Key=key)
        with self.assertRaises(ValueError):
            s.put_object(Bucket="lgd-business-assets",Key=KEY,Body=b"x",ContentType="text/plain")
        f.assert_not_called()

    def test_namespace_reopen_and_cleanup_only_own_objects(self):
        p=MemoryProvider()
        a,b=ScopedStorage(p.factory),ScopedStorage(p.factory)
        for s in (a,b):
            s.put_object(Bucket=TEST_BUCKET,Key=KEY,Body=b"abc",ContentType="text/plain")
        self.assertNotEqual(a.prefix,b.prefix)
        self.assertEqual(a.get_object(Bucket=TEST_BUCKET,Key=KEY)["Body"].read(),b"abc")
        a.cleanup()
        self.assertEqual(set(p.objects),{b.prefix+KEY})
        b.delete_object(Bucket=TEST_BUCKET,Key=KEY)
        self.assertFalse(p.objects)
        self.assertGreaterEqual(p.clients,5)

    def test_uncertain_write_cleanup_and_no_overwrite(self):
        p=MemoryProvider()
        s=ScopedStorage(p.factory)
        p.objects[s.prefix+KEY]=b"existing"
        with self.assertRaises(RuntimeError):
            s.put_object(Bucket=TEST_BUCKET,Key=KEY,Body=b"x",ContentType="text/plain")
        s.cleanup()
        self.assertEqual(p.objects[s.prefix+KEY],b"existing")
        p.objects.clear()
        p.fail_put=True
        with self.assertRaises(RuntimeError):
            s.put_object(Bucket=TEST_BUCKET,Key=KEY,Body=b"x",ContentType="text/plain")
        s.cleanup()
        self.assertFalse(p.objects)

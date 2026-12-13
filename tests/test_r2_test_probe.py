import io
import unittest
from dataclasses import replace
from unittest.mock import Mock
from botocore.exceptions import ClientError
from scripts.preprod.r2_test_probe import config, run_probe, TEST_BUCKET, CONFIRMATION


def cfg():
    return config("https://"+"a"*32+".eu.r2.cloudflarestorage.com",TEST_BUCKET,
                  "b"*32,"c"*64,CONFIRMATION)


class R2ProbeTests(unittest.TestCase):
    def test_refuse_wrong_bucket_before_any_client(self):
        for bucket in ("lgd-business-assets","other",""):
            factory=Mock()
            with self.assertRaises(ValueError):
                run_probe(replace(cfg(),bucket=bucket),factory)
            factory.assert_not_called()

    def test_refuse_wrong_endpoints(self):
        for endpoint in ("http://"+"a"*32+".eu.r2.cloudflarestorage.com",
                         "https://"+"a"*32+".r2.cloudflarestorage.com",
                         "https://"+"a"*32+".eu.r2.cloudflarestorage.com:443",
                         "https://example.com","https://"+"a"*32+".eu.r2.cloudflarestorage.com/x"):
            factory=Mock()
            with self.assertRaises(ValueError):
                run_probe(replace(cfg(),endpoint=endpoint),factory)
            factory.assert_not_called()

    def test_confirm_and_hide_credentials(self):
        c=cfg()
        self.assertNotIn(c.secret,repr(c))
        self.assertNotIn(c.access,repr(c))
        with self.assertRaises(ValueError):
            config(c.endpoint,c.bucket,c.access,c.secret,"")
    
    def exercise(self, corrupt=False, fail_put=False, existing=False):
        objects={}
        calls=[]
        clients=[]
        class Fake:
            def check(self, bucket, key):
                assert bucket==TEST_BUCKET and key.startswith("_diagnostics/b73c/")
                calls.append((bucket,key))
            def head_object(self, *, Bucket, Key):
                self.check(Bucket,Key)
                if existing or Key in objects:
                    return {}
                raise ClientError({"ResponseMetadata":{"HTTPStatusCode":404},
                                   "Error":{"Code":"404"}},"HeadObject")
            def put_object(self, *, Bucket, Key, Body, ContentType):
                self.check(Bucket,Key)
                objects[Key]=Body
                if fail_put:
                    raise RuntimeError("simulated uncertain write")
            def get_object(self, *, Bucket, Key):
                self.check(Bucket,Key)
                return {"Body":io.BytesIO(b"corrupt" if corrupt else objects[Key])}
            def delete_object(self, *, Bucket, Key):
                self.check(Bucket,Key)
                objects.pop(Key,None)
            def close(self):
                pass
        def factory(c):
            f=Fake()
            clients.append(f)
            return f
        if corrupt or fail_put or existing:
            with self.assertRaises(RuntimeError):
                run_probe(cfg(),factory)
        else:
            self.assertTrue(run_probe(cfg(),factory))
            self.assertEqual(len(clients),3)
        self.assertEqual(objects,{})
        self.assertTrue(calls)
        if existing:
            self.assertEqual(len(calls),1)

    def test_write_reopen_read_delete(self):
        self.exercise()
    def test_corruption_still_cleans(self):
        self.exercise(corrupt=True)
    def test_uncertain_write_still_cleans(self):
        self.exercise(fail_put=True)
    def test_never_overwrite_existing(self):
        self.exercise(existing=True)

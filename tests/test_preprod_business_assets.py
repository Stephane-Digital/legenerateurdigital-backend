import json
import os
import unittest
from unittest.mock import patch, MagicMock

from services import business_document_extraction as ext
from preprod_business_assets import MAX_REQUEST


class ExtractionEnvironmentTests(unittest.TestCase):
    def test_subprocess_gets_only_allowlisted_environment(self):
        with patch.dict(os.environ,{"LGD_PREPROD_R2_SECRET":"fake-storage-secret",
                                   "DATABASE_URL":"fake-db-secret","SECRET_KEY":"fake-jwt-secret"}):
            with patch.object(ext.subprocess,"run") as run:
                run.return_value=MagicMock(returncode=0,stdout=json.dumps({"text":"test"}).encode())
                self.assertEqual(ext.extract_document("test.txt",b"test")["text"],"test")
                self.assertEqual(set(run.call_args.kwargs["env"]),{"PATH","LANG","LC_ALL","PYTHONNOUSERSITE"})
                self.assertTrue(run.call_args.kwargs["close_fds"])

    def test_request_limit(self):
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
        from preprod_business_assets import UploadLimit
        app=FastAPI()
        @app.post("/business-assets")
        async def receive(request:Request):
            return {"size":len(await request.body())}
        app.add_middleware(UploadLimit)
        with TestClient(app) as client:
            self.assertEqual(client.post("/business-assets",content=b"x",headers={"content-length":str(MAX_REQUEST+1)}).status_code,413)
            self.assertEqual(client.post("/business-assets",content=b"x",headers={"content-length":"2"}).status_code,400)
            self.assertEqual(client.post("/business-assets",content=b"x").json(),{"size":1})

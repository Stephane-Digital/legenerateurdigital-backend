import unittest
from unittest.mock import patch, MagicMock
import socket
import preprod_bootstrap as boot
import preprod_r2_runtime as r2

HOST="dpg-testfixture123-a"
ENV={"APP_ENV":"preproduction","LGD_PREPROD_BOOTSTRAP":"1","RENDER_SERVICE_NAME":boot.SERVICE,
     "RENDER_GIT_BRANCH":boot.BRANCH,"RENDER_GIT_REPO_SLUG":boot.REPO,
     "LGD_PREPROD_FRONTEND_ORIGIN":boot.FRONT,"LGD_PREPROD_DB_HOST":HOST,
     "DATABASE_URL":f"postgresql://{boot.ROLE}:fakepw@{HOST}/{boot.DB}",
     "LGD_PREPROD_RUNTIME":"business-v1","LGD_PREPROD_SCHEMA_INIT":"off",
     "RENDER_EXTERNAL_HOSTNAME":r2.HOST}
LIVE=ENV|dict(zip(r2.KEYS,(r2.MODE,"https://"+"a"*32+".eu.r2.cloudflarestorage.com","b"*32,"c"*64)))
KEY="business/"+"f"*64+"/12345678-1234-1234-1234-123456789abc"


class RuntimeStorageTests(unittest.TestCase):
    def test_strict_opt_in_and_identity(self):
        self.assertIsNone(r2.load_config(ENV))
        c=r2.load_config(LIVE)
        self.assertNotIn("c"*64,repr(c))
        for field,value in (("RENDER_GIT_BRANCH","main"),("RENDER_SERVICE_NAME","production"),
          ("RENDER_EXTERNAL_HOSTNAME","production.example"),("LGD_PREPROD_B6","vercel-rollback-v1"),
          ("R2_BUCKET_NAME","lgd-business-assets"),("AWS_ACCESS_KEY_ID","unexpected"),
          ("LGD_PREPROD_R2_BUCKET","lgd-business-assets"),(r2.KEYS[0],"off"),
          (r2.KEYS[1],"https://"+"a"*32+".r2.cloudflarestorage.com"),
          (r2.KEYS[1],LIVE[r2.KEYS[1]]+"/lgd-business-assets-test"),
          (r2.KEYS[2],"short"),(r2.KEYS[3],"short")):
            with self.subTest(field=field),self.assertRaises(boot.PreprodRejected):
                r2.load_config(LIVE|{field:value})

    def test_wrong_bucket_and_key_never_create_connection(self):
        c=r2.TestStorage(r2.load_config(LIVE))
        with patch.object(r2.http.client,"HTTPSConnection") as factory:
            for bucket,key in (("lgd-business-assets",KEY),(r2.BUCKET,"../x"),(r2.BUCKET,KEY+"?x=1")):
                with self.assertRaises(ValueError):
                    c.get_object(Bucket=bucket,Key=key)
            factory.assert_not_called()

    def test_signing_path_no_redirect_and_verified_delete(self):
        c=r2.TestStorage(r2.load_config(LIVE))
        with patch.object(r2.http.client,"HTTPSConnection") as factory:
            conn=factory.return_value
            response=conn.getresponse.return_value
            response.status=200
            response.read.return_value=b"synthetic"
            self.assertEqual(c.get_object(Bucket=r2.BUCKET,Key=KEY)["Body"].read(),b"synthetic")
            self.assertEqual(factory.call_args.args,(c.config.host,443))
            args=conn.request.call_args
            self.assertEqual(args.args,("GET","/"+r2.BUCKET+"/"+KEY))
            self.assertIn("AWS4-HMAC-SHA256",args.kwargs["headers"]["Authorization"])
            self.assertNotIn(c.config.secret,str(args))
            conn.close.assert_called_once()
            response.status=302
            with self.assertRaises(RuntimeError):
                c.get_object(Bucket=r2.BUCKET,Key=KEY)
            self.assertEqual(conn.request.call_count,2)
        with patch.object(c,"_request",side_effect=[200,204,404]) as req:
            c.put_object(Bucket=r2.BUCKET,Key=KEY,Body=b"x",ContentType="application/octet-stream")
            c.delete_object(Bucket=r2.BUCKET,Key=KEY)
            self.assertEqual([x.args[0] for x in req.call_args_list],["PUT","DELETE","HEAD"])

    def test_egress_scope_and_private_ip_refusal(self):
        host=r2.load_config(LIVE).host
        self.assertFalse(r2.permits("socket.getaddrinfo",(host,443)))
        self.assertFalse(r2.permits("socket.connect",(object(),("1.1.1.1",443))))
        with self.assertRaises(PermissionError):
            r2._connect(host,("example.invalid",443),1)
        def resolve(*args,**kwargs):
            self.assertTrue(r2.permits("socket.getaddrinfo",(host,443)))
            self.assertFalse(r2.permits("socket.getaddrinfo",("example.invalid",443)))
            return [(socket.AF_INET,socket.SOCK_STREAM,6,"",("127.0.0.1",443))]
        with patch.object(r2.socket,"getaddrinfo",side_effect=resolve),patch.object(r2.socket,"socket") as make:
            with self.assertRaises(OSError):
                r2._connect(host,(host,443),1)
            make.assert_not_called()
        self.assertFalse(r2.permits("socket.getaddrinfo",(host,443)))

    def test_exact_socket_and_cleanup(self):
        host=r2.load_config(LIVE).host
        target=("1.1.1.1",443)
        sock=MagicMock()
        def connect(address):
            self.assertTrue(r2.permits("socket.connect",(sock,address)))
            self.assertFalse(r2.permits("socket.connect",(object(),address)))
            self.assertFalse(r2.permits("socket.connect",(sock,("1.0.0.1",443))))
        sock.connect.side_effect=connect
        with patch.object(r2.socket,"getaddrinfo",return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,"",target)]),patch.object(r2.socket,"socket",return_value=sock):
            self.assertIs(r2._connect(host,(host,443),1),sock)
        self.assertFalse(r2.permits("socket.connect",(sock,target)))

    def test_conditional_put_signed_and_conflict_refused(self):
        c=r2.TestStorage(r2.load_config(LIVE))
        with patch.object(r2.http.client,"HTTPSConnection") as factory:
            conn=factory.return_value
            conn.getresponse.return_value.status=412
            with self.assertRaises(RuntimeError):
                c.put_object(Bucket=r2.BUCKET,Key=KEY,Body=b"x",ContentType="application/octet-stream")
            conn.request.assert_called_once()
            headers=conn.request.call_args.kwargs["headers"]
            self.assertEqual(headers["If-None-Match"],"*")
            self.assertIn("if-none-match",headers["Authorization"])

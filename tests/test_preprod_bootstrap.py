import unittest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient
import preprod_bootstrap as p

HOST="dpg-testfixture123-a"
ENV={"APP_ENV":"preproduction","LGD_PREPROD_BOOTSTRAP":"1","RENDER_SERVICE_NAME":p.SERVICE,
     "RENDER_GIT_BRANCH":p.BRANCH,"RENDER_GIT_REPO_SLUG":p.REPO,"LGD_PREPROD_FRONTEND_ORIGIN":p.FRONT,
     "LGD_PREPROD_DB_HOST":HOST,"DATABASE_URL":f"postgresql://{p.ROLE}:fake%40pw@{HOST}/{p.DB}"}


class BootstrapTests(unittest.TestCase):
    def test_exact_identity(self):
        c=p.load_config(ENV)
        self.assertEqual((c.host,c.password),(HOST,"fake@pw"))
        self.assertNotIn("fake@pw",repr(c))

    def test_wrong_service_or_branch_or_repo(self):
        for key in ("APP_ENV","LGD_PREPROD_BOOTSTRAP","RENDER_SERVICE_NAME","RENDER_GIT_BRANCH","RENDER_GIT_REPO_SLUG","LGD_PREPROD_FRONTEND_ORIGIN"):
            with self.subTest(key=key),self.assertRaises(p.PreprodRejected):
                p.load_config(dict(ENV,**{key:"production"}))

    def test_reject_production_and_other_db(self):
        for raw in (ENV["DATABASE_URL"].replace(p.DB,"production"),
                    ENV["DATABASE_URL"].replace(p.ROLE,"postgres"),
                    ENV["DATABASE_URL"].replace(HOST,"dpg-other-a"),
                    ENV["DATABASE_URL"].replace(HOST,HOST+".frankfurt-postgres.render.com"),
                    ENV["DATABASE_URL"].replace(HOST,HOST+":6432"),
                    ENV["DATABASE_URL"]+"?host=production",
                    ENV["DATABASE_URL"]+"?sslmode=disable"):
            with self.assertRaises(p.PreprodRejected):
                p.load_config(dict(ENV,DATABASE_URL=raw))

    def test_refuse_provider_keys(self):
        for key in ("OPENAI_API_KEY","RESEND_API_KEY","LGD_SIO_V2_MODE","SUPABASE_KEY","AWS_ACCESS_KEY_ID","JWT_SECRET","LGD_ADMIN_KEY"):
            with self.assertRaises(p.PreprodRejected):
                p.load_config(dict(ENV,**{key:"not-a-real-secret"}))

    @patch.object(p.psycopg2,"connect")
    def test_database_readonly_identity(self,connect):
        conn=connect.return_value
        cur=conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value=(p.DB,p.ROLE,"180001","on")
        p.verify_database(p.load_config(ENV))
        self.assertEqual(connect.call_args.kwargs["sslmode"],"require")
        conn.set_session.assert_called_once_with(readonly=True,autocommit=True)
        conn.close.assert_called_once()
        self.assertEqual(cur.execute.call_count,1)

    @patch.object(p.psycopg2,"connect")
    def test_server_mismatch_and_error_redacted(self,connect):
        cur=connect.return_value.cursor.return_value.__enter__.return_value
        for row in (("production",p.ROLE,"180001","on"),(p.DB,"postgres","180001","on"),
                    (p.DB,p.ROLE,"170001","on"),(p.DB,p.ROLE,"180001","off")):
            cur.fetchone.return_value=row
            with self.assertRaises(p.PreprodRejected):p.verify_database(p.load_config(ENV))
        connect.side_effect=RuntimeError("sensitive connection detail")
        with self.assertRaises(p.PreprodRejected) as ctx:p.verify_database(p.load_config(ENV))
        self.assertNotIn("sensitive",str(ctx.exception))

    def test_reject_libpq_override(self):
        for key in ("PGHOSTADDR","PGSERVICE","PGSERVICEFILE","PGOPTIONS"):
            with self.assertRaises(p.PreprodRejected):
                p.load_config(dict(ENV,**{key:"unexpected"}))

    def test_init_requires_exact_opt_in(self):
        with patch.dict("os.environ",dict(ENV,LGD_PREPROD_SCHEMA_INIT="wrong"),clear=True),patch.object(p,"verify_database"),patch.object(p,"initialize_schema") as initialize:
            with self.assertRaises(p.PreprodRejected):p.create_app()
            initialize.assert_not_called()

    def test_default_does_not_initialize(self):
        with patch.dict("os.environ",ENV,clear=True),patch.object(p,"verify_database"),patch.object(p,"initialize_schema") as initialize:
            p.create_app()
            initialize.assert_not_called()

    def test_explicit_init_and_read_only_health(self):
        with patch.dict("os.environ",dict(ENV,LGD_PREPROD_SCHEMA_INIT="apply-v1"),clear=True),patch.object(p,"verify_database"),patch.object(p,"initialize_schema") as initialize,patch.object(p.psycopg2,"connect") as connect,patch.object(p.preprod_schema,"verify_schema") as verify:
            client=TestClient(p.create_app())
            initialize.assert_called_once()
            result=client.get("/health")
            self.assertEqual(result.status_code,200)
            self.assertEqual(result.json()["schema"],p.preprod_schema.VERSION)
            connect.return_value.set_session.assert_called_once_with(readonly=True,autocommit=True)
            verify.assert_called_once()
            initialize.assert_called_once()

    def test_bad_config_before_connection(self):
        with patch.dict("os.environ",{},clear=True),patch.object(p,"verify_database") as verify:
            with self.assertRaises(p.PreprodRejected):p.create_app()
            verify.assert_not_called()

    def test_health_only_and_cors(self):
        with patch.dict("os.environ",ENV,clear=True),patch.object(p,"verify_database") as verify:
            client=TestClient(p.create_app())
            r=client.get("/health",headers={"Origin":p.FRONT})
            self.assertEqual(r.json()["mode"],"read_only_bootstrap")
            self.assertEqual(r.headers["access-control-allow-origin"],p.FRONT)
            r=client.get("/health",headers={"Origin":"https://legenerateurdigital.com"})
            self.assertNotIn("access-control-allow-origin",r.headers)
            for path in ("/docs","/openapi.json","/auth/consume-token","/admin/trial-shield/checks","/webhooks/systemeio/v2/payment"):
                self.assertEqual(client.get(path).status_code,404)
                self.assertEqual(client.post(path).status_code,404)
            verify.side_effect=p.PreprodRejected("private")
            self.assertEqual(client.get("/health").status_code,503)

if __name__=="__main__":
    unittest.main()

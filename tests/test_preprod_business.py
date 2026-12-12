import unittest
from unittest.mock import patch
import preprod_bootstrap as boot
import preprod_business as p

HOST="dpg-testfixture123-a"
ENV={"APP_ENV":"preproduction","LGD_PREPROD_BOOTSTRAP":"1","RENDER_SERVICE_NAME":boot.SERVICE,
    "RENDER_GIT_BRANCH":boot.BRANCH,"RENDER_GIT_REPO_SLUG":boot.REPO,
    "LGD_PREPROD_FRONTEND_ORIGIN":boot.FRONT,"LGD_PREPROD_DB_HOST":HOST,
    "DATABASE_URL":f"postgresql://{boot.ROLE}:fakepw@{HOST}/{boot.DB}",
    "LGD_PREPROD_RUNTIME":"business-v1","LGD_PREPROD_SCHEMA_INIT":"off",
    **{k:chr(97+i)*64 for i,k in enumerate(p.KEYS)}}


class BusinessGuardTests(unittest.TestCase):
    def test_exact_mode_and_secret_isolation(self):
        r=p.load_runtime(ENV)
        self.assertNotIn("a"*64,repr(r))
        for key in ("LGD_PREPROD_RUNTIME","LGD_PREPROD_SCHEMA_INIT"):
            with self.assertRaises(boot.PreprodRejected):
                p.load_runtime(dict(ENV,**{key:"apply-v1"}))
        for key in p.KEYS:
            with self.assertRaises(boot.PreprodRejected):
                p.load_runtime(dict(ENV,**{key:"short"}))
        with self.assertRaises(boot.PreprodRejected):
            p.load_runtime(dict(ENV,**{p.KEYS[1]:ENV[p.KEYS[0]]}))

    def test_provider_and_database_overrides_rejected(self):
        for key in ("OPENAI_API_KEY","RESEND_API_KEY","SYSTEMEIO_API_KEY","TWILIO_AUTH_TOKEN",
                    "LGD_SIO_V2_MODE","LGD_TRIAL_TURNSTILE_SECRET_KEY","PGPASSWORD","DATABASE_READ_URL",
                    "JWT_SECRET","ADMIN_EMAILS","ALGORITHM","CORS_ORIGINS"):
            with self.subTest(key=key),self.assertRaises(boot.PreprodRejected):
                p.load_runtime(dict(ENV,**{key:"not-a-real-secret"}))

    def test_no_startup_before_schema_check(self):
        with patch.dict("os.environ",ENV,clear=True),patch.object(p,"verify_installed",side_effect=boot.PreprodRejected("test")),patch.object(p,"configure_runtime") as configure:
            with self.assertRaises(boot.PreprodRejected):p.create_app()
            configure.assert_not_called()

    def test_python_egress_denied(self):
        for event in ("socket.connect","socket.sendto","socket.getaddrinfo"):
            with self.assertRaises(PermissionError):
                p.reject_python_egress(event,("example.invalid",))
        p.reject_python_egress("socket.getaddrinfo",("0.0.0.0",))

    def test_config_uses_test_only_and_ssl(self):
        with patch.dict("os.environ",{},clear=True):
            import os
            p.configure_runtime(p.load_runtime(ENV))
            self.assertEqual(os.environ["LGD_TRIAL_SHIELD_MODE"],"observe")
            self.assertEqual(os.environ["LGD_SIO_V2_MODE"],"off")
            self.assertEqual(os.environ["LGD_SIO_ACTIVATION_MAIL_MODE"],"off")
            self.assertEqual(os.environ["LGD_TRIAL_TURNSTILE_MODE"],"off")
            self.assertIn("sslmode=require",os.environ["DATABASE_URL"])
            self.assertNotEqual(os.environ["LGD_SIO_V2_IDENTITY_SECRET"],ENV[p.KEYS[3]])

    def test_startup_error_does_not_expose_sensitive_values(self):
        with patch.dict("os.environ",ENV,clear=True),patch.object(p,"verify_installed"),patch.object(p,"configure_runtime",side_effect=RuntimeError("sensitive-placeholder")):
            with self.assertRaises(boot.PreprodRejected) as ctx:
                p.create_app()
            self.assertNotIn("sensitive-placeholder",str(ctx.exception))

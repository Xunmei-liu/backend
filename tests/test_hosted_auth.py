import os
import subprocess
import sys
import unittest


class HostedAuthTests(unittest.TestCase):
    def run_auth(self, **settings):
        env = {key: value for key, value in os.environ.items() if key not in {
            "AUTH_MODE", "K_SERVICE", "RENDER", "SUPABASE_URL", "SUPABASE_JWT_ISSUER",
        }}
        env.update(settings)
        return subprocess.run(
            [sys.executable, "-c", "import backend.auth"],
            env=env, capture_output=True, text=True,
        )

    def test_dev_auth_stays_local(self):
        self.assertEqual(self.run_auth(AUTH_MODE="dev").returncode, 0)
        for host in ("K_SERVICE", "RENDER"):
            with self.subTest(host=host):
                result = self.run_auth(AUTH_MODE="dev", **{host: "true"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("not allowed on a deployed service", result.stderr)

    def test_render_uses_supabase(self):
        result = self.run_auth(
            RENDER="true", AUTH_MODE="supabase",
            SUPABASE_URL="https://demo.supabase.co",
            SUPABASE_JWT_ISSUER="https://demo.supabase.co/auth/v1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()

from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class RenderStartTests(unittest.TestCase):
    def run_start(self, **overrides):
        with tempfile.TemporaryDirectory() as directory:
            for command in ("python", "gunicorn"):
                path = Path(directory, command)
                path.write_text(
                    '#!/bin/sh\nprintf "%s %s\\n" "$(basename "$0")" "$*"\n'
                    'printf "issuer=%s\\n" "$SUPABASE_JWT_ISSUER"\n'
                    'exit "${MOCK_EXIT:-0}"\n'
                )
                path.chmod(0o755)
            env = {
                "PATH": f"{directory}:/usr/bin:/bin",
                "DATABASE_URL": "postgresql://test:placeholder@localhost/demo",
                "SUPABASE_URL": "https://demo.supabase.co/",
                "CORS_ORIGINS": "https://demo.vercel.app",
                "GEMINI_API_KEY": "test-only",
                "GOOGLE_CREDENTIALS": "test-only",
                "AUTH_MODE": "supabase",
                "PORT": "10001",
                **overrides,
            }
            return subprocess.run(
                ["sh", "deploy/start-render.sh"], cwd=ROOT, env=env,
                capture_output=True, text=True,
            )

    def test_migrates_before_serving(self):
        result = self.run_start()
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], "python -m flask --app backend.app_factory:create_app db upgrade")
        self.assertEqual(lines[1], "issuer=https://demo.supabase.co/auth/v1")
        self.assertIn("gunicorn backend.wsgi:app --bind 0.0.0.0:10001 --workers 1", lines[2])

    def test_migration_failure_stops_startup(self):
        result = self.run_start(MOCK_EXIT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("gunicorn", result.stdout)

    def test_openrouter_does_not_require_gemini_key(self):
        result = self.run_start(AI_PROVIDER="openrouter", ACCESSFLOW_OPENROUTER_API_KEY="test-only", GEMINI_API_KEY="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gunicorn", result.stdout)

    def test_explicit_provider_requires_its_own_key(self):
        for settings in (
            {"AI_PROVIDER": "openrouter"},
            {"AI_PROVIDER": "gemini", "GEMINI_API_KEY": "", "ACCESSFLOW_OPENROUTER_API_KEY": "test-only"},
            {"AI_PROVIDER": "invalid"},
        ):
            with self.subTest(settings=settings):
                result = self.run_start(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_rejects_local_configuration(self):
        for settings in ({"AUTH_MODE": "dev"}, {"DATABASE_URL": "sqlite:///db.sqlite"}):
            with self.subTest(settings=settings):
                result = self.run_start(**settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()

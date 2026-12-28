"""The paths left open by the deployed app's sign-in must each check a secret."""

import fnmatch
import json
import re
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app

ROOT = Path(__file__).resolve().parents[2]
HARMLESS = {"/api/health"}


class OpenPathTests(unittest.TestCase):
    def test_open_paths_refuse_callers_without_their_secret(self):
        source = (ROOT / "secure-app.sh").read_text(encoding="utf-8")
        patterns = json.loads(re.search(r"^OPEN_PATHS='(.+)'$", source, re.MULTILINE).group(1))
        client = TestClient(app)
        checked = set()
        for route in app.routes:
            path = getattr(route, "path", "")
            if path in HARMLESS or not any(fnmatch.fnmatch(path, pattern) for pattern in patterns):
                continue
            url = re.sub(r"\{.+?\}", "x", path)
            for method in route.methods - {"HEAD", "OPTIONS"}:
                with self.subTest(method=method, path=path):
                    reply = client.request(method, url, headers={"X-Cron-Secret": "wrong"}, json={})
                    self.assertIn(reply.status_code, {400, 401, 403, 503})
                    checked.add(path)
        self.assertIn("/api/telegram/webhook", checked)
        self.assertTrue(any(path.startswith("/api/cron/") for path in checked))

    def test_deployments_apply_the_lock(self):
        for script in ("deploy.sh", "update.sh"):
            with self.subTest(script=script):
                self.assertRegex((ROOT / script).read_text(encoding="utf-8"), r"(?m)^[^#]*/secure-app\.sh\"")


if __name__ == "__main__":
    unittest.main()

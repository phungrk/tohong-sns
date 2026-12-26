"""Test cho những đường chạy chính trong repo này. Chạy: python3 -m unittest discover -s tests

Máy chủ giả ở 127.0.0.1 đóng vai Threads và Slack; git tạm đóng vai GitHub. Token, khoá sinh lúc chạy.
Workflow được chạy thật từng bước `run:` (cần PyYAML; thiếu thì phần đó bị bỏ qua).
"""
import base64
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(ROOT, "bin"))
import sns_ed25519  # noqa: E402

try:
    import yaml
except ImportError:
    yaml = None


class Fake(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *args):
        pass

    def _reply(self):
        size = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(size).decode()
        path = urllib.parse.urlsplit(self.path).path
        Fake.calls.append((self.command, path, raw))
        if path == "/slack":
            body = {}
        elif path.endswith("/threads"):
            body = {"id": "c1"}
        elif path.endswith("/threads_publish"):
            body = {"id": "m1"}
        elif path.endswith("/c1"):
            body = {"status": "FINISHED"}
        else:
            body = {"id": "m1", "permalink": "https://www.threads.net/@x/post/m1"}
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _reply


class Vectors(unittest.TestCase):
    def test_rfc8032_vector(self):
        seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
                            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
        self.assertEqual(sns_ed25519.public_key(seed), pub)
        self.assertEqual(sns_ed25519.sign(seed, b""), sig)
        self.assertTrue(sns_ed25519.verify(pub, b"", sig))
        self.assertFalse(sns_ed25519.verify(pub, b"x", sig))


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        Fake.calls = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:%d" % server.server_address[1]
        seed = secrets.token_bytes(32)
        der = bytes.fromhex("302e020100300506032b657004220420") + seed
        fake_bin = os.path.join(self.tmp, "fake-bin")
        os.makedirs(fake_bin)
        with open(os.path.join(fake_bin, "sleep"), "w") as handle:
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(fake_bin, "sleep"), 0o755)
        self.env = {
            "PATH": fake_bin + os.pathsep + os.environ["PATH"], "HOME": self.tmp, "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "THREADS_API_BASE": base, "SNS_SLACK_WEBHOOK_URL": base + "/slack", "THREADS_USER_ID": "1",
            "THREADS_ACCESS_TOKEN": "gia-" + secrets.token_hex(16), "SNS_APPROVAL_KEY_ID": "s1",
            "SNS_APPROVAL_SIGNING_KEY": base64.b64encode(der).decode(),
            "SNS_APPROVAL_PUBLIC_KEYS": "s1=" + base64.b64encode(sns_ed25519.public_key(seed)).decode(),
        }
        self.remote = os.path.join(self.tmp, "remote.git")
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", self.remote)
        seed_dir = os.path.join(self.tmp, "seed")
        shutil.copytree(ROOT, seed_dir, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "seed"],
                     ["remote", "add", "origin", self.remote], ["push", "-q", "origin", "main"]):
            self.git(seed_dir, *args)

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True).stdout

    def clone(self, name):
        path = os.path.join(self.tmp, name)
        self.git(self.tmp, "clone", "-q", self.remote, path)
        return path

    def run_in(self, cwd, *cmd, **env):
        return subprocess.run(cmd, cwd=cwd, env=dict(self.env, **env), capture_output=True, text=True, timeout=120)

    def add(self, cwd, queue, when=None):
        when = when or datetime.now(timezone(timedelta(hours=7))) + timedelta(minutes=5)
        result = self.run_in(cwd, "bin/sns", "add", "--platform", "threads", "--at", when.strftime("%Y-%m-%d %H:%M"),
                             "--text", "Chào", "--by", "test", SNS_QUEUE_DIR=queue)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.splitlines()[-1])

    def remote_post(self, post_id):
        return json.loads(self.git(self.tmp, "--git-dir", self.remote, "show", "main:docs/posts/%s.json" % post_id))

    def publishes(self):
        return [c for c in Fake.calls if c[1].endswith("/threads_publish")]

    def approve(self, cwd, post):
        event = os.path.join(self.tmp, "event.json")
        with open(event, "w") as handle:
            json.dump({"action": "created", "issue": {"number": 1}, "sender": {"login": "phungrk"},
                       "comment": {"body": "/ok %s %s" % (post["id"], post["fingerprint"][:8]),
                                   "user": {"login": "phungrk", "type": "User"},
                                   "performed_via_github_app": None}}, handle)
        return self.run_in(cwd, "bin/sns", "approve", "--event", event, SNS_QUEUE_DIR="docs")

    def run_workflow(self, name, cwd, **extra):
        with open(os.path.join(cwd, ".github", "workflows", name), encoding="utf-8") as handle:
            flow = yaml.safe_load(handle)
        (job,) = flow["jobs"].values()
        failed = False
        output = ""
        for step in job["steps"]:
            if "run" not in step or (failed and step.get("if") != "always()"):
                continue
            env = dict(flow.get("env") or {})
            for source in (job.get("env"), step.get("env")):
                env.update({k: v for k, v in (source or {}).items() if "${{" not in str(v)})
            env.update(extra, RUNNER_TEMP=self.tmp)
            result = self.run_in(cwd, "bash", "-eo", "pipefail", "-c", step["run"], **env)
            output += result.stdout + result.stderr
            failed = failed or result.returncode != 0
        return failed, output


@unittest.skipIf(yaml is None, "thiếu PyYAML")
class Workflows(Sandbox):
    def test_branch_post_is_taken_in_approved_published_once_then_cancel_refused(self):
        agent = self.clone("agent")
        self.git(agent, "checkout", "-q", "-b", "claude/thu")
        post = self.add(agent, "sns-data", datetime.now(timezone(timedelta(hours=7))) + timedelta(minutes=2))
        self.git(agent, "add", "-A")
        self.git(agent, "commit", "-q", "-m", "bài")
        self.git(agent, "push", "-q", "origin", "claude/thu")

        failed, output = self.run_workflow("sns-run.yml", self.clone("run1"))
        self.assertFalse(failed, output)
        self.assertIsNone(self.remote_post(post["id"])["approval"])
        self.assertEqual(self.publishes(), [])

        approver = self.clone("approve")
        self.assertIn('"approved"', self.approve(approver, post).stdout)
        self.assertEqual(self.run_in(approver, "bash", "scripts/sns-persist.sh").returncode, 0)

        later = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        failed, output = self.run_workflow("sns-run.yml", self.clone("run2"), SNS_NOW=later)
        self.assertFalse(failed, output)
        self.assertEqual(self.remote_post(post["id"])["state"], "published")
        self.assertEqual(len(self.publishes()), 1)
        index = self.git(self.tmp, "--git-dir", self.remote, "show", "main:docs/index.html")
        self.assertIn('data-status="published"', index)

        failed, output = self.run_workflow("sns-cancel.yml", self.clone("cancel"), CANCEL_ID=post["id"])
        self.assertTrue(failed)
        self.assertIn("not_cancellable", output)

    def test_cancel_workflow(self):
        work = self.clone("w")
        post = self.add(work, "docs")
        self.assertEqual(self.run_in(work, "bash", "scripts/sns-persist.sh").returncode, 0)
        failed, output = self.run_workflow("sns-cancel.yml", self.clone("cancel"), CANCEL_ID=post["id"])
        self.assertFalse(failed, output)
        self.assertEqual(self.remote_post(post["id"])["state"], "cancelled")


class Safety(Sandbox):
    def test_commit_of_code_then_reverted_is_still_refused(self):
        work = self.clone("w")
        before = self.git(self.tmp, "--git-dir", self.remote, "rev-parse", "main")
        with open(os.path.join(work, "bin", "sns"), "a") as handle:
            handle.write("# tạm\n")
        self.git(work, "commit", "-qam", "code")
        self.git(work, "revert", "--no-edit", "HEAD")
        self.add(work, "docs")
        result = self.run_in(work, "bash", "scripts/sns-persist.sh")
        self.assertIn("PERSIST_REFUSED bin/sns", result.stdout)
        self.assertEqual(before, self.git(self.tmp, "--git-dir", self.remote, "rev-parse", "main"))

    def test_unpushed_commit_is_not_reported_as_noop(self):
        work = self.clone("w")
        post = self.add(work, "docs")
        hook = os.path.join(self.remote, "hooks", "pre-receive")
        with open(hook, "w") as handle:
            handle.write("#!/bin/sh\nexit 1\n")
        os.chmod(hook, 0o755)
        self.assertEqual(self.run_in(work, "bash", "scripts/sns-persist.sh").returncode, 1)
        self.assertEqual(self.run_in(work, "bash", "scripts/sns-persist.sh").returncode, 1)
        os.remove(hook)
        self.assertIn("PERSIST_OK", self.run_in(work, "bash", "scripts/sns-persist.sh").stdout)
        self.assertEqual(self.remote_post(post["id"])["state"], "pending")

    def test_approval_redo_keeps_cancel_that_arrived_first(self):
        work = self.clone("w")
        post = self.add(work, "docs")
        self.run_in(work, "bash", "scripts/sns-persist.sh")
        approver, canceller = self.clone("a"), self.clone("c")
        self.approve(approver, post)
        self.run_in(canceller, "bin/sns", "cancel", post["id"], "--by", "x", SNS_QUEUE_DIR="docs")
        self.run_in(canceller, "bash", "scripts/sns-persist.sh")
        event = os.path.join(self.tmp, "event.json")
        redo = "bin/sns approve --event %s > out.json" % event
        result = self.run_in(approver, "bash", "scripts/sns-persist.sh", "--redo", redo, SNS_QUEUE_DIR="docs")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.remote_post(post["id"])["state"], "cancelled")
        self.assertIsNone(self.remote_post(post["id"])["approval"])
        with open(os.path.join(approver, "out.json")) as handle:
            self.assertIn("not_pending", handle.read())

    def test_signing_key_that_does_not_match_public_key_signs_nothing(self):
        work = self.clone("w")
        post = self.add(work, "docs")
        self.env["SNS_APPROVAL_PUBLIC_KEYS"] = "s1=" + base64.b64encode(sns_ed25519.public_key(bytes(32))).decode()
        self.assertEqual(self.approve(work, post).returncode, 3)

    def test_edit_after_container_or_renamed_image_is_not_published(self):
        work = self.clone("w")
        post = self.add(work, "docs")
        self.approve(work, post)
        later = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.run_in(work, "bin/sns", "run", SNS_QUEUE_DIR="docs", SNS_NOW=later)
        path = os.path.join(work, "docs", "posts", post["id"] + ".json")
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        value["text"] = "Đã sửa"
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(value, handle)
        self.run_in(work, "bin/sns", "run", SNS_QUEUE_DIR="docs", SNS_NOW=later)
        self.assertEqual(self.publishes(), [])

    def test_intake_refuses_symlinked_folders(self):
        work = self.clone("w")
        outside = os.path.join(self.tmp, "outside")
        self.add(work, outside)
        source = os.path.join(self.tmp, "source")
        os.makedirs(source)
        os.symlink(os.path.join(outside, "posts"), os.path.join(source, "posts"))
        result = self.run_in(work, "bin/sns", "intake", "--from", source, SNS_QUEUE_DIR="docs")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(os.path.exists(os.path.join(work, "docs", "posts")))


if __name__ == "__main__":
    unittest.main()

"""Generate a daily issue through an optional local Wolfdesk agent API."""
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from .journal import worker_lock


def issue_matches(report, day):
    return (isinstance(report, dict) and report.get("asOf") == day
            and report.get("analysisHorizon") == "today" and isinstance(report.get("picks"), list))


def save_issue(destination, issue):
    with tempfile.NamedTemporaryFile("w", dir=destination.parent, prefix=".newsletter-", delete=False) as output:
        temp_path = Path(output.name)
        try:
            json.dump(issue, output)
            output.flush()
            os.replace(temp_path, destination)
        finally:
            temp_path.unlink(missing_ok=True)


def generate(app, state, day):
    from .api import NoRedirect

    destination = state / "options-newsletter.json"
    with worker_lock(state, "newsletter.lock", nonblocking=True, quiet_if_busy=True):
        try:
            saved = json.loads(destination.read_text())
            if issue_matches(saved, day):
                return
        except (OSError, ValueError):
            pass
        # The agent uses its own configured research providers and a private scratch database.
        # Its ephemeral cookie is valid only on this loopback instance.
        with tempfile.TemporaryDirectory(prefix="wolfdesk-newsletter-") as temp:
            token = secrets.token_hex(32)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            app_env = {k: v for k, v in os.environ.items() if k not in ("ALPACA_API_KEY", "ALPACA_API_SECRET")}
            env = {**app_env, "NODE_ENV": "production", "DATABASE_PROVIDER": "sqlite",
                   "SQLITE_PATH": str(Path(temp) / "reports.db"), "NEXT_TELEMETRY_DISABLED": "1",
                   "WOLFDESK_AGENT_COOKIE_NAME": "local_newsletter_agent", "WOLFDESK_AGENT_COOKIE_VALUE": token}
            process = subprocess.Popen(["node", "node_modules/next/dist/bin/next", "start", "--hostname", "127.0.0.1",
                                        "--port", str(port)], cwd=app, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            opener = build_opener(ProxyHandler({}), NoRedirect())
            def report(params):
                url = f"http://127.0.0.1:{port}/agent/report/top-options/10?" + urlencode(params)
                request = Request(url, headers={"Cookie": "local_newsletter_agent=" + token})
                with opener.open(request, timeout=15) as response:
                    data = json.load(response)
                if data.get("agent") != "wolfdesk-agent":
                    raise ValueError("Unexpected local newsletter response")
                return data
            try:
                for _ in range(60):
                    if process.poll() is not None:
                        raise RuntimeError("Local Wolfdesk agent exited")
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                            break
                    except OSError:
                        time.sleep(0.25)
                job = report({"horizon": "today", "asOf": day, "refresh": "1"})["job"]["id"]
                deadline = time.monotonic() + 300
                while time.monotonic() < deadline:
                    data = report({"jobId": job})
                    status = data["job"]["status"]
                    if status == "completed":
                        result = data.get("result") or {}
                        if not issue_matches(result, day):
                            raise ValueError("Local issue does not match requested trading session")
                        saved = {"asOf": day, "analysisHorizon": "today", "picks": result["picks"],
                                 "generatedAt": data["job"]["completedAt"], "origin": "local Wolfdesk agent"}
                        save_issue(destination, saved)
                        return
                    if status not in ("queued", "running"):
                        raise RuntimeError("Local newsletter generation failed")
                    time.sleep(4)
                raise TimeoutError("Local newsletter generation timed out")
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    generate(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])

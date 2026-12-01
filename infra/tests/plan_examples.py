"""Run both example plans against local STS and EKS responses, using locked providers."""

import json
import os
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs

INFRA = Path(__file__).resolve().parents[1]


def check_example(root: str, environment: str, account_id: str) -> None:
    source = INFRA / root
    cluster = f"permits-{environment}"

    class AwsReads(BaseHTTPRequestHandler):
        def reply(self, body: str, content_type: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path != "/" or parse_qs(body).get(b"Action") != [
                b"GetCallerIdentity"
            ]:
                self.send_error(404)
                return
            self.reply(
                f"<GetCallerIdentityResponse><GetCallerIdentityResult>"
                f"<Arn>arn:aws:iam::{account_id}:user/fixture</Arn><UserId>FIXTURE</UserId>"
                f"<Account>{account_id}</Account></GetCallerIdentityResult></GetCallerIdentityResponse>",
                "text/xml",
            )

        def do_GET(self) -> None:
            if self.path != f"/clusters/{cluster}":
                self.send_error(404)
                return
            self.reply(
                json.dumps(
                    {
                        "cluster": {
                            "name": cluster,
                            "arn": f"arn:aws:eks:us-east-1:{account_id}:cluster/{cluster}",
                            "status": "ACTIVE",
                            "version": "1.32",
                            "createdAt": 1704067200,
                            "endpoint": endpoint,
                            "certificateAuthority": {"data": ""},
                            "resourcesVpcConfig": {"vpcId": "vpc-0123456789abcdef0"},
                        }
                    }
                ),
                "application/json",
            )

    with (
        TemporaryDirectory() as temporary,
        HTTPServer(("127.0.0.1", 0), AwsReads) as server,
    ):
        work = Path(temporary)
        for file in [*source.glob("*.tf"), source / ".terraform.lock.hcl"]:
            shutil.copyfile(file, work / file.name)
        endpoint = f"http://127.0.0.1:{server.server_port}"
        (work / "example_override.tf.json").write_text(
            json.dumps(
                {
                    "terraform": {"backend": {"local": {}}},
                    "provider": {
                        "aws": {"endpoints": [{"sts": endpoint, "eks": endpoint}]}
                    },
                }
            )
        )
        # Each check has empty state, fake credentials, and a proxy that rejects external requests.
        fixture_env = {
            "PATH": os.defpath,
            "HOME": temporary,
            "CHECKPOINT_DISABLE": "1",
            "AWS_ACCESS_KEY_ID": "fixture",
            "AWS_SECRET_ACCESS_KEY": "fixture",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_ENDPOINT_URL": endpoint,
            "HTTP_PROXY": endpoint,
            "HTTPS_PROXY": endpoint,
            "NO_PROXY": "127.0.0.1",
        }
        tf = shutil.which("terraform")
        if tf is None:
            raise SystemExit("Install Terraform 1.10 or later.")
        providers = source / ".terraform/providers"
        if not providers.is_dir():
            raise SystemExit(
                f"Initialize providers first: terraform -chdir={source} init -backend=false"
            )
        variables = INFRA / "environments" / environment / f"{root}.tfvars.example"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            print(f"{environment} {root}", flush=True)
            for args in [
                [
                    "init",
                    "-input=false",
                    "-lockfile=readonly",
                    f"-plugin-dir={providers}",
                ],
                ["validate"],
                ["plan", "-input=false", f"-var-file={variables}"],
            ]:
                run = subprocess.run(
                    [tf, *args, "-no-color"],
                    check=False,
                    cwd=work,
                    env=fixture_env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if run.returncode:
                    raise SystemExit(run.stdout + run.stderr)
                for line in run.stdout.splitlines():
                    if line.startswith(("Plan:", "Success!", "Warning:")):
                        print(line, flush=True)
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    for env, account in [("staging", "111111111111"), ("prod", "222222222222")]:
        for stage in ["foundation", "cluster"]:
            check_example(stage, env, account)

# Owns the lifecycle of the local signup web server, worker and storage services.
# DynamoDB Local runs in a loopback-published container with its own named volume.
# MinIO stores versioned objects under ignored var/local and exposes a local console.
# The application gets synthetic AWS credentials and explicit loopback SDK endpoints.
# First startup seeds an example template and password without overwriting prior data.
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.request import urlopen

import boto3
from botocore.exceptions import ClientError
from server import LocalWeb

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "var/local"
PORT = 8180
DB_PORT, S3_PORT, CONSOLE = 18181, 18182, 18183
DB, S3 = f"http://127.0.0.1:{DB_PORT}", f"http://127.0.0.1:{S3_PORT}"
BUCKET = "signup-test-archive"
REGION = "us-east-1"


def configure():
    for key in list(os.environ):
        if key.startswith("AWS_"):
            del os.environ[key]
    origin = f"http://127.0.0.1:{PORT}"
    os.environ.update(
        AWS_CONFIG_FILE=os.devnull,
        AWS_SHARED_CREDENTIALS_FILE=os.devnull,
        AWS_ACCESS_KEY_ID="signuplocal",
        AWS_SECRET_ACCESS_KEY="synthetic-local-only",
        AWS_DEFAULT_REGION=REGION,
        AWS_EC2_METADATA_DISABLED="true",
        AWS_ENDPOINT_URL=origin,
        AWS_ENDPOINT_URL_DYNAMODB=DB,
        AWS_ENDPOINT_URL_S3=S3,
        ADMIN_URL=origin,
        COGNITO_URL=origin,
        FORM_ORIGINS=origin,
        CLIENT_ID="local-client",
        POOL_ID="us-east-1_local",
        ARCHIVE_BUCKET=BUCKET,
        REQUEST_TABLE="SignupLocalRequests",
        PASSWORD_TABLE="SignupLocalPasswords",
        SES_SENDER="materials@example.org",
        DAILY_LIMIT="100",
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    boto3.DEFAULT_SESSION = None


def seed():
    db = boto3.client("dynamodb")
    for name in (os.environ["REQUEST_TABLE"], os.environ["PASSWORD_TABLE"]):
        try:
            db.describe_table(TableName=name)
        except db.exceptions.ResourceNotFoundException:
            db.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        db.get_waiter("table_exists").wait(
            TableName=name, WaiterConfig={"Delay": 1, "MaxAttempts": 30}
        )
    try:
        db.put_item(
            TableName=os.environ["PASSWORD_TABLE"],
            Item={
                "pk": {"S": "solutions"},
                "password": {"S": "local-example-solution"},
            },
            ConditionExpression="attribute_not_exists(pk)",
        )
    except db.exceptions.ConditionalCheckFailedException:
        pass
    s3 = boto3.client("s3")
    if BUCKET not in [b["Name"] for b in s3.list_buckets()["Buckets"]]:
        s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key="templates/approval.txt",
            Body=b"Your local solution password is {{password}}.",
            IfNoneMatch="*",
        )
    except ClientError as err:
        if err.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
            raise


def run():
    os.umask(0o077)
    rt = (
        os.environ.get("LOCAL_RUNTIME")
        or shutil.which("finch")
        or shutil.which("docker")
    )
    binary = os.environ.get("MINIO_BIN", "minio")
    if not shutil.which(binary):
        binary = (
            str(ROOT.parent / "e11-course/etc/e11-cli/bin/minio")
            if binary == "minio"
            else binary
        )
    if not rt or not shutil.which(binary):
        sys.exit("Install Docker/Finch and MinIO, or set LOCAL_RUNTIME and MINIO_BIN.")
    site = Path(os.getenv("SITE_ROOT", str(ROOT / "form")))
    STATE.mkdir(parents=True, exist_ok=True)
    configure()
    with ExitStack() as cleanup:
        app = LocalWeb(PORT, STATE, site)
        cleanup.callback(app.server_close)
        for port in (DB_PORT, S3_PORT, CONSOLE):
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", port))
        cid = (
            subprocess.check_output(
                [
                    rt,
                    "run",
                    "--detach",
                    "--name",
                    "digitalcorpora-signup-devdb",
                    "-p",
                    f"127.0.0.1:{DB_PORT}:8000",
                    "-v",
                    "digitalcorpora-signup-devdb:/data",
                    "--user",
                    "0:0",
                    "amazon/dynamodb-local:latest",
                    "-jar",
                    "DynamoDBLocal.jar",
                    "-sharedDb",
                    "-dbPath",
                    "/data",
                ],
                text=True,
            )
            .strip()
            .splitlines()[-1]
        )
        cleanup.callback(subprocess.run, [rt, "rm", cid], check=False)
        cleanup.callback(subprocess.run, [rt, "stop", cid], check=False)
        log = cleanup.enter_context((STATE / "minio.log").open("a"))
        proc = subprocess.Popen(
            [
                binary,
                "server",
                str(STATE / "objects"),
                "--address",
                f"127.0.0.1:{S3_PORT}",
                "--console-address",
                f"127.0.0.1:{CONSOLE}",
            ],
            env=dict(
                os.environ,
                MINIO_ROOT_USER="signuplocal",
                MINIO_ROOT_PASSWORD="synthetic-local-only",
            ),
            stdout=log,
            stderr=log,
        )

        def stop_minio():
            proc.terminate()
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        cleanup.callback(stop_minio)
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError("MinIO stopped; inspect var/local/minio.log")
            try:
                with (
                    urlopen(S3 + "/minio/health/ready", timeout=0.5),
                    socket.create_connection(("127.0.0.1", DB_PORT), 0.5),
                ):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError("Local storage services failed to start")
        seed()
        (STATE / "pid").write_text(str(os.getpid()))
        cleanup.callback((STATE / "pid").unlink, missing_ok=True)
        stop = threading.Event()

        def worker():
            while not stop.wait(2):
                try:
                    app.tick()
                except Exception as err:
                    print(f"Local worker failed: {err}", file=sys.stderr, flush=True)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        cleanup.callback(stop.set)
        print(f"Ready: {app.origin}/ (admin or reviewer / local-demo)", flush=True)
        app.serve_forever()


def stop_running():
    pidfile = STATE / "pid"
    if not pidfile.exists():
        sys.exit("No active local signup server recorded.")
    pid = int(pidfile.read_text())
    listener = subprocess.run(
        ["lsof", "-a", "-p", str(pid), f"-iTCP:{PORT}", "-sTCP:LISTEN", "-t"],
        capture_output=True,
        text=True,
    )
    cmd = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True
    )
    if listener.stdout.strip() != str(pid) or not cmd.stdout.strip().endswith(
        " dev/run.py"
    ):
        sys.exit("Saved PID does not match the local signup server.")
    os.kill(pid, signal.SIGTERM)
    for _ in range(150):
        if (
            not Path(pidfile).exists()
            and subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode
        ):
            return
        time.sleep(0.1)
    sys.exit("Local server shutdown has not completed.")


if __name__ == "__main__":

    def shutdown(*unused):
        raise KeyboardInterrupt

    if sys.argv[1:] == ["stop"]:
        stop_running()
        sys.exit(0)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        run()
    except KeyboardInterrupt:
        pass

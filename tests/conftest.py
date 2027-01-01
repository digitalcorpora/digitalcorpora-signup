# Starts real DynamoDB Local and MinIO in temporary directories for the suite.
# Loopback-only connections, throwaway credentials, and isolated ports keep
# request and mail fixtures separate from operational data and AWS accounts.
# Session-scoped processes are terminated even if a test or startup fails.
# Each test gets its own request table, password table and versioned bucket.
import os
import socket
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import boto3
import consumer_domains
import pytest
from store import Store


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session", autouse=True)
def local_aws():
    # Botocore reads the operator's profile even with explicit test credentials.
    with pytest.MonkeyPatch.context() as env:
        for key in list(os.environ):
            if key.startswith("AWS_"):
                env.delenv(key)
        env.setenv("AWS_CONFIG_FILE", os.devnull)
        env.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
        env.setenv("AWS_EC2_METADATA_DISABLED", "true")
        yield


@pytest.fixture(scope="session")
def endpoints(tmp_path_factory):
    root = tmp_path_factory.mktemp("services")
    jar = Path(os.environ["DYNAMODB_JAR"]).resolve()
    if not jar.is_file():
        pytest.fail("Set DYNAMODB_JAR to DynamoDBLocal.jar")
    dp, sp, cp = port(), port(), port()
    env = dict(
        os.environ,
        MINIO_ROOT_USER="integration",
        MINIO_ROOT_PASSWORD="synthetic-local-only",
    )
    commands = [
        [
            "java",
            f"-Djava.library.path={jar.parent / 'DynamoDBLocal_lib'}",
            "-jar",
            str(jar),
            "-inMemory",
            "-sharedDb",
            "-port",
            str(dp),
        ],
        [
            os.environ["MINIO_BIN"],
            "server",
            "--address",
            f"127.0.0.1:{sp}",
            "--console-address",
            f"127.0.0.1:{cp}",
            str(root / "objects"),
        ],
    ]
    processes = []
    try:
        for i, cmd in enumerate(commands):
            with (root / f"service-{i}.log").open("w") as log:
                processes.append(
                    subprocess.Popen(cmd, cwd=root, env=env, stdout=log, stderr=log)
                )
        for proc, p in zip(processes, (dp, sp)):
            for _ in range(200):
                if proc.poll() is not None:
                    pytest.fail(f"Service stopped; see {root}")
                try:
                    with socket.create_connection(("127.0.0.1", p), 0.2):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                pytest.fail(f"Service startup timed out; see {root}")
        yield dp, sp
    finally:
        for proc in processes:
            proc.terminate()
        for proc in processes:
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@pytest.fixture
def services(endpoints, monkeypatch):
    args = dict(
        region_name="us-east-1",
        aws_access_key_id="integration",
        aws_secret_access_key="synthetic-local-only",
    )
    db = boto3.client(
        "dynamodb", endpoint_url=f"http://127.0.0.1:{endpoints[0]}", **args
    )
    s3 = boto3.client("s3", endpoint_url=f"http://127.0.0.1:{endpoints[1]}", **args)
    tag = uuid4().hex
    for table in ["requests" + tag, "password" + tag]:
        db.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    bucket = "archive" + tag
    s3.create_bucket(Bucket=bucket)
    s3.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    for key, val in dict(
        PASSWORD_TABLE="password" + tag,
        ARCHIVE_BUCKET=bucket,
        ADMIN_URL="https://signup.example.org",
        SES_SENDER="team@example.org",
    ).items():
        monkeypatch.setenv(key, val)
    return Store(db, "requests" + tag), s3, db


@pytest.fixture(autouse=True)
def local_providers(tmp_path, monkeypatch):
    source = tmp_path / "consumer_domains.txt"
    source.write_text("gmail.com\noutlook.com\nyahoo.com\n")
    monkeypatch.setattr(consumer_domains, "SOURCE", source.as_uri())
    monkeypatch.setattr(consumer_domains, "_expires", 0)

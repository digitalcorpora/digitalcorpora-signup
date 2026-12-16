#!/usr/bin/env python3
# Builds a Linux ARM64 Python 3.13 Lambda artifact without deploying resources.
# Dependencies are resolved as platform wheels instead of using the host ABI.
# Both Lambda handlers share this bundle and the same validated application models.
# The artifact is separate from Zola's public directory and contains no credentials.
# SAM validation checks the accompanying infrastructure template locally.
# Explicit AWS account selection and production authorization are required to deploy.
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]

if __name__ == "__main__":
    destination = ROOT / ".aws-sam/form"
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "--platform", "manylinux2014_aarch64", "--python-version", "3.13", "--implementation", "cp", "--abi", "cp313", "--only-binary=:all:", "--target", str(destination), "-r", str(ROOT / "backend/requirements.txt")], check=True)
    shutil.copyfile(ROOT / "backend/app.py", destination / "app.py")
    subprocess.run(["sam", "validate", "--lint", "--template-file", str(ROOT / "backend/template.yaml"), "--region", "us-west-2"], check=True)

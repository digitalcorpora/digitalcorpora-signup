# SAM calls one target per Lambda and supplies its isolated ARTIFACTS_DIR.
# Both functions use the same Python modules and pinned runtime requirements.
# Linux x86_64 CPython 3.13 wheels make the bundle portable from a macOS checkout.
# Copy only application sources and dependencies into the deployment artifact.
# PYTHON_BOOT selects the local Python interpreter used to install wheels.
PYTHON_BOOT ?= python3.13
.PHONY: build-Web build-Worker
build-Web build-Worker:
	$(PYTHON_BOOT) -m pip install --disable-pip-version-check --only-binary=:all: --implementation cp --python-version 3.13 --abi cp313 --platform manylinux2014_x86_64 --target "$(ARTIFACTS_DIR)" -r requirements.txt
	cp *.py "$(ARTIFACTS_DIR)/"
	cp -R assets "$(ARTIFACTS_DIR)/"

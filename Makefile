# Local development and checks for the standalone AWS request service.
# PYTHON_BOOT creates .venv; PYTHON selects its interpreter.
# DYNAMODB_JAR and MINIO_BIN select local integration-test executables.
# The fixture starts disposable services on loopback with synthetic credentials.
# FORM_ORIGINS and DAILY_LIMIT govern public intake; ADMIN_URL points to the dashboard.
# COGNITO_URL, POOL_ID and CLIENT_ID select the sign-in provider and app client.
# REQUEST_TABLE, PASSWORD_TABLE, ARCHIVE_BUCKET and SES_SENDER select AWS resources.
# CHROME_BIN optionally selects installed Chrome for the browser check.
PYTHON_BOOT ?= python3.13
PYTHON ?= .venv/bin/python
DYNAMODB_JAR ?=
MINIO_BIN ?= minio
.PHONY: setup check test lint package browser
setup:
	$(PYTHON_BOOT) -m venv .venv
	$(PYTHON) -m pip install -r service/requirements.txt pytest playwright
test:
	PYTHONPATH=service DYNAMODB_JAR="$(DYNAMODB_JAR)" MINIO_BIN="$(MINIO_BIN)" $(PYTHON) -m pytest -q tests/test_workflow.py
lint:
	sam validate --lint --region us-east-1
browser:
	PYTHONPATH=service DYNAMODB_JAR="$(DYNAMODB_JAR)" MINIO_BIN="$(MINIO_BIN)" $(PYTHON) -m pytest -q tests/browser_workflow.py tests/inbox_views.py
check: lint test
package:
	sam build

# LOCAL_RUNTIME selects Finch/Docker; MINIO_BIN selects the MinIO server.
# SITE_ROOT optionally selects a Zola checkout to test in place of the bundled form.
.PHONY: local local-stop
local:
	PYTHONPATH=service MINIO_BIN="$(MINIO_BIN)" $(PYTHON) dev/run.py

local-stop:
	PYTHONPATH=service $(PYTHON) dev/run.py stop

.PHONY: local-smoke
local-smoke:
	PYTHONPATH=service $(PYTHON) -m pytest -q tests/local_stack.py

.PHONY: local-domain-check
local-domain-check:
	PYTHONPATH=service $(PYTHON) -m pytest -q tests/local_stack.py::test_consumer_domain_block

.PHONY: local-admin-entry-check
local-admin-entry-check:
	PYTHONPATH=service $(PYTHON) -m pytest -q tests/local_stack.py::test_admin_add_applicant

# Optional operator SSO. OP_BYPASS_AWS skips the shell's 1Password picker.
# AWS_PROFILE and AWS_CONFIG_FILE select the private profile and its region.
# AWS_SHARED_CREDENTIALS_FILE and AWS_EC2_METADATA_DISABLED isolate credentials.
# AWS_IGNORE_CONFIGURED_ENDPOINT_URLS keeps AWS calls off inherited test endpoints.
# dev/aws.envrc clears inherited AWS key, token, role, container and region settings.
.PHONY: aws-env-check aws-sso-login aws-identity
aws-env-check:
	@cmp -s dev/aws.envrc .envrc || { echo "Review and install dev/aws.envrc (see README.md)." >&2; exit 1; }
	@direnv exec "$(CURDIR)" sh -ec '\
		test "$$OP_BYPASS_AWS" = 1; \
		test "$$AWS_PROFILE" = digitalcorpora-signup; \
		test "$$AWS_IGNORE_CONFIGURED_ENDPOINT_URLS" = true; \
		test "$$AWS_CONFIG_FILE" -ef var/aws-config && \
		aws configure get sso_account_id | grep -Ex "[0-9]{12}" || \
			{ echo "Configure signup SSO (see README.md)." >&2; exit 1; }'

aws-sso-login: aws-env-check
	direnv exec "$(CURDIR)" aws sso login --profile digitalcorpora-signup

aws-identity: aws-env-check
	direnv exec "$(CURDIR)" aws sts get-caller-identity --profile digitalcorpora-signup --query '{Account:Account,Arn:Arn}' --output json --no-cli-pager

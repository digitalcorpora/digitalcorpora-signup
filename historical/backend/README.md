# Instructor requests: prepared, not deployed

This describes the existing SMTP submission prototype. The agreed next version
adds Cognito administrator accounts, authenticated decision links and dashboard,
SES responses, administrator-only three-day reminders, rejection reasons, and
private S3 outgoing-email archiving. See
[the solution-request plan](../docs/solution-requests.md) for the requirements and
open decisions. Those extensions are not implemented by the code below. The
prototype's consumer-email-domain rejection will be removed so these requests
can be reviewed by an administrator.

Two Python 3.13 ARM64 Lambda functions share `app.py`:

1. `submit_handler`: accepts JSON from the configured static-site origin, validates
   fields with Pydantic, enforces a daily global request limit, and writes DynamoDB.
2. `notify_handler`: consumes new request keys from DynamoDB Streams and emails
   the administrator through a configured SMTP server using verified TLS.

Accepted requests are durable before the browser sees success. Numeric counts
must be nonnegative integers, text fields have bounded lengths, the profile must
be an HTTP(S) URL, and listed consumer email providers are rejected. Institutional
eligibility is reviewed by a person; the service never fetches applicant URLs or
automatically distributes passwords. A hidden honeypot suppresses obvious bots.
CORS and origin checking are not authentication or comprehensive bot protection.

Browser retries with the same request UUID and content are idempotent. A UUID
reused with different details is rejected. Stream delivery uses conditional
leases and skips already-sent records. SMTP failures are recorded and retried by
the stream mapping for up to one hour, with at most four actual SMTP attempts.
Waiting for an abandoned sender's 90-second lease does not exhaust a retry count.
SMTP can
accept a message just before a timeout/crash, so exactly-once email delivery is
not guaranteed; stable Message-ID values help identify duplicates. Failed or
pending requests remain in DynamoDB for manual recovery until retention expiry.

## Prerequisites and deployment

The AWS account has not been created. First establish the intended account,
region, IAM deployment identity, free-tier eligibility, and SMTP provider access.
Verify the SMTP provider accepts connections from Lambda and does not require a
fixed outbound IP. No customer VPC or NAT gateway is needed for a publicly
reachable SMTP server. This stack uses no SES, API Gateway, or CloudFront.

Create **one Secrets Manager secret** with these keys using a secure AWS interface:

| Key | Purpose |
|---|---|
| `host` | SMTP hostname matching its TLS certificate. |
| `port` | SMTP port; normally 587 or 465. |
| `mode` | `starttls` or `ssl`; plaintext SMTP is not supported. |
| `username`, `password` | Authenticated SMTP credentials. |
| `sender` | Fixed authenticated sender address. |
| `recipient` | Fixed project-administrator recipient. |

The applicant appears only in Reply-To, never as the authenticated sender or
recipient. The runtime IAM policy grants access only to the specified secret and
request table. Avoid a customer-managed KMS key unless its decrypt permission and
cost are deliberately added; the template assumes the default AWS-managed key.

Run `make package-form` from the repository root. It downloads Linux ARM64 Python
3.13 wheels into `.aws-sam/form/` and performs SAM lint validation. Building this
artifact makes no AWS resource changes. Deployment is a separate, authorized step:

```sh
sam deploy --template-file backend/template.yaml --resolve-s3 \
  --stack-name digitalcorpora-instructor-requests --capabilities CAPABILITY_IAM \
  --parameter-overrides SMTPSecretArn=EXISTING_SECRET_ARN \
  --profile EXPLICIT_NEW_ACCOUNT_PROFILE --region EXPLICIT_REGION
```

After deployment, test invalid input, duplicate submissions, persistence, SMTP
connectivity, administrator receipt, notification retries, and origin handling
through the actual Function URL. Then rebuild the website with its verified
`FormEndpoint` output:

```sh
make check FORM_ENDPOINT=https://YOUR_FUNCTION.lambda-url.REGION.on.aws/
```

Add the later HTTPS S3 **origin** (without path) to the stack's AllowedOrigins
before moving the site there. Keep a low daily cap, bounded log retention, and
account-level billing alerts; public invocation is not a hard guarantee of $0.
Use DynamoDB provisioned capacity for its capacity free allowance. The current
AWS free account plan and any organization-shared allowances require verification
for this new account; perpetual free-tier eligibility is not assumed.

## Recovery

Inspect the request table for `notification_status` equal to `failed`, `pending`,
or an abandoned `sending` state whose lease has expired.
An operator with invoke permission can replay a single record by invoking the
`NotificationFunction` stack output with this JSON payload:

```json
{"retry_request_id": "REQUEST_UUID"}
```

Already-sent records are skipped. An active lease must expire before a retry.
If four SMTP attempts have already been made, an operator must first diagnose the
failure and explicitly reset the attempt count before invoking a manual replay.
An expired/removed request cannot be replayed. DynamoDB TTL deletion is eventual;
the application retention interval is 365 days by default. The table is retained
when the stack is deleted, so deletion does not silently discard requests.

## Runtime variables

| Variable | Purpose |
|---|---|
| `REQUEST_TABLE` | Request table name supplied by CloudFormation. |
| `SMTP_SECRET_ID` | ARN/identifier of the preconfigured SMTP secret; no secret value. |
| `ALLOWED_ORIGINS` | Comma-separated exact permitted website origins. |
| `DAILY_REQUEST_LIMIT` | Global accepted-request budget per UTC day, default 100. |
| `RETENTION_DAYS` | Request retention interval, default 365. |

## Validation evidence

`make test` covers validation and conversion logic. `make integration` uses real
DynamoDB Local and a loopback SMTP receiver with verified test TLS and SMTP AUTH.
No services are mocked. `make package-form` validates Linux dependencies and SAM
syntax locally. These checks do not establish deployed IAM permissions, stream
delivery, actual SMTP-provider acceptance, DNS, or receipt at the real mailbox.

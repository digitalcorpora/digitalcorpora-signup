# Digital Corpora solution requests

This standalone service accepts the static site's existing instructor form at `POST /requests`. An administrator opens a link in an individual notification, signs in with a Cognito username and password, and reviews the original submission at `/admin`. The dashboard shows pending requests, decision history, monthly intake, pending age, decision time, rejection reasons, student totals on approvals, and mail outcomes.

The request-service pages use bundled Pure.css 3.0.0 with its BSD license in `service/assets/`. Administrator notices and reminders include titled HTML review links and a plain-text alternative. The local inbox shows the MIME sent date and time in UTC, including advances of the simulated clock.

The admin dashboard accepts the full reference number from the applicant acknowledgment. **Download all requests (CSV)** exports one row per request, including applicant details, pending/approved/rejected status, UTC timestamps, reviewer ID and rejection reason. The downloaded file contains private applicant information.

## Requests and mail

- The web Lambda validates the submission and asks applicants using a listed consumer email domain for their institutional address. The form fetches the domain list from the request API with GET and checks it in JavaScript. The backend repeats the check on each new submission before consuming quota, creating a record, or scheduling email. Both use exact domain matches against the [live provider feed](https://github.com/Validemailchecker/free-email-provider-domains). The backend caches the downloaded list for five minutes per process. If it cannot obtain a valid list after expiry, new submissions receive a retry message. The feed provider receives no applicant data. One DynamoDB transaction saves the form, reserves daily quota, and queues the applicant acknowledgment and a separate notice for each enabled member of the Cognito `administrators` group. A retry using the same request ID and data returns the original reference. The initial transaction supports up to 97 administrators.
- Email links preserve the selected request and action through Cognito sign-in. Review links are read-only. An authenticated same-origin POST records the first decision, administrator ID, timestamp, rejection reason or approval-template version, and queues the applicant response. A rejection can refer the applicant to their faculty advisor, ask for a university address, or give a custom reason.
- EventBridge invokes a worker every minute. A pending request first becomes eligible for reminders after 72 hours. Each eligible administrator gets a separate reminder and its own subsequent 72-hour interval after SES acceptance. Decisions stop future reminders. A send already claimed when an administrator decides may still arrive.
- All application mail goes through a private MIME archive before SES. S3 keys follow `email/{applicant_id}/{timestamp}.eml`. DynamoDB stores the corresponding `email#{timestamp}` metadata and links it to the request and outgoing job. Administrators can download the archived bytes from request history. Approval archives include the rendered solution password.
- The worker records SES acceptance separately from failed and uncertain submissions. If a send times out or the worker stops during submission, check the outcome before using the dashboard recovery buttons. The worker never automatically resubmits an uncertain send. SES acceptance measures handoff to the provider. Inbox delivery and bounces require separate evidence.
- Request records, decision history, passwords, versioned templates and outgoing mail have no automatic deletion policy. Only disposable daily quota counters expire. The small-volume worker and dashboard use paginated table scans. Monitor duration and read capacity as retained history grows.

## Try the whole workflow locally

Run `make setup` once, then `make local`. Open [the request form](http://127.0.0.1:8180/). The launcher starts the HTTP server, the mail worker, a real DynamoDB Local container and a real MinIO server. It uses the form template and JavaScript bundled in this repository. Use synthetic data. The local inbox and storage console are developer inspection tools.

1. Submit the form, then open the [local inbox](http://127.0.0.1:8180/inbox). The applicant gets an acknowledgment and both test administrators get separate notifications. Refresh the inbox after the worker runs (every two seconds).
2. Click **Advance three days and run reminders** while the request is pending. Each click advances the entire local application's clock by 72 hours. You can repeat it to see the next reminder cycle.
3. Open an administrator notification and follow its review link. Sign in as `admin` or `reviewer` with the synthetic password `local-demo`. The `reader` account takes the same password and is denied administrator access.
4. Approve the request or select a rejection reason. Inspect the applicant's email in the inbox and download its archived MIME copy from the request history. Use the [dashboard](http://127.0.0.1:8180/admin) for decisions and statistics.

Applicants who cannot use their institutional address can email the project administrator using the link on the public form. In the dashboard, **Add applicant** creates one pending request using a name, email and optional institution. This records the signed-in administrator and skips the consumer-domain lookup for that request. Acknowledgments, review, and decision emails follow the usual workflow.

The local inbox filters messages in the browser by text (including the reference and message body), message type, and request view. **Decision required** shows administrator notices and reminders for requests still pending. After a decision, refresh the inbox: those notices move to **Other**, and the applicant’s approval or rejection appears under **Decision sent** once delivered. **Age** is the time since each email was sent, in whole minutes (m), hours (h), or days (d), as of the last refresh. The date tabs use the request submission date and the simulated clock, and include open and decided requests. **All time** includes every capture. **Export everything (ZIP)** downloads the original email files regardless of filters. The authenticated dashboard provides the separate requests-and-resolutions CSV.

DynamoDB Local listens at `127.0.0.1:18181`; the request table is `SignupLocalRequests` and the password table is `SignupLocalPasswords`. The MinIO S3 endpoint is `127.0.0.1:18182` and its [console](http://127.0.0.1:18183/) uses the local credentials `signuplocal` / `synthetic-local-only`. The versioned bucket is `signup-test-archive`. Records persist in the container volume `digitalcorpora-signup-devdb`. MinIO objects, captured mail, and the test clock persist under ignored `var/local/`.

The sign-in provider implements the OAuth code/PKCE exchange and the Cognito operations this application uses. The SES substitute captures outgoing MIME files. The production application and worker run their regular handlers against these local endpoints. Real Cognito configuration, IAM, SES inbox delivery, and EventBridge scheduling require staging verification.

Use Ctrl-C in the launch terminal or `make local-stop` from another terminal (requires `lsof` and `ps`). Restart with `make local`. The automated browser walkthrough, `make local-smoke`, targets the running stack, creates four synthetic requests, and advances its clock twice. Set `CHROME_BIN` to an installed Chrome executable if Playwright Chromium is unavailable.

Prerequisites include a running Finch or Docker runtime with the `amazon/dynamodb-local:latest` image, a native MinIO binary. `LOCAL_RUNTIME` overrides Finch/Docker selection, `MINIO_BIN` selects MinIO, and `SITE_ROOT` optionally selects a Zola checkout to test its copy of the public form. On this workstation the launcher can use the existing MinIO binary in the sibling E11 checkout. It supplies its own synthetic SDK credentials and loopback endpoints.

## Run locally

Use Python 3.13, AWS SAM CLI, Java compatible with your DynamoDB Local release, and a MinIO server executable. No AWS credentials or real applicant data are needed for the tests.

```sh
make setup
make check DYNAMODB_JAR=/path/to/DynamoDBLocal.jar MINIO_BIN=/path/to/minio
make browser DYNAMODB_JAR=/path/to/DynamoDBLocal.jar MINIO_BIN=/path/to/minio CHROME_BIN=/path/to/chrome
make package
```

`make check` lints the SAM template and exercises the workflow with disposable DynamoDB Local and MinIO processes. The test fixtures clear inherited AWS settings and ignore operator profiles. `make package` builds both Lambda bundles under `.aws-sam/build/` with Linux x86-64 wheels. The browser check follows an authenticated email deep link, submits a preset rejection, and opens decision history at mobile width. It supplies a synthetic authenticated identity in place of live Cognito. Build outputs, local settings and private records do not belong in Git.

## AWS CLI sign-in for operators

Local development needs no AWS account. For operator access, install AWS CLI v2
and enable the direnv hook in your shell. Get the IAM Identity Center start URL,
SSO region, account ID, permission set and service region from the operator.
These identities are separate from the Cognito accounts used to review requests.

From the checkout root, review [dev/aws.envrc](dev/aws.envrc) before installing
it. If you already have an `.envrc`, compare it first. The copy below preserves
an existing file. The Make targets expect a matching copy.

```sh
mkdir -p var
cp -n dev/aws.envrc .envrc
direnv allow .
direnv exec . aws configure sso --profile digitalcorpora-signup
make aws-env-check
make aws-identity
```

Use `digitalcorpora-signup` as the SSO session name. Choose the designated
account and permission set. The wizard signs you in and saves settings to
ignored `var/aws-config`. Keep that file private. The CLI manages its own token
cache outside the checkout. `make aws-env-check` checks the directory settings
and prints the configured 12-digit account ID offline. Verify the live account and role
from `make aws-identity` before using AWS. To renew access, use `make aws-sso-login`
or simply `aws sso login` in the directory. Leaving the directory restores the
previous shell environment.

## Configure a staging deployment

1. Select the AWS account and region. Verify a sending identity in SES and establish permission to send to the intended recipients. Configure a separately identifiable staging stack and a test recipient for each path.
2. Review `template.yaml`. For an authorized deployment use the built SAM template, a unique `DomainPrefix`, an SES-verified `SesSender`, and the exact HTTPS static-site origins in `FormOrigins`. `DailyLimit` defaults to 100 accepted submissions per UTC day. SAM creates an HTTP API, two Lambdas, a one-minute schedule, a private versioned S3 bucket, two retained DynamoDB tables, and the Cognito pool, client and administrator group. Billing depends on use.
3. As an AWS operator, open Cognito → User pools → the pool identified by the stack’s `UserPool` output → Users → Create user. Give each reviewer a username and verified individual email address. Choose email invitation to send temporary credentials for first sign-in, or deliver credentials separately. Applicants submit without Cognito accounts. Add each to the `administrators` group. Suppress Cognito invitation mail when provisioning if delivering credentials separately. Group membership controls both authorization and request notifications. Verify there is at least one enabled administrator before opening submissions.
4. Place the approved response as UTF-8 plain text at `templates/approval.txt` in the private bucket, with the literal placeholder `{{password}}`. Supply links and wording in that template. Use a secure operator interface to set the `SolutionPasswordTable` item with string partition key `pk` equal to `solutions` and string attribute `password` containing the solution password. The worker alone among the service roles can read this table. Approval pins the S3 version. The worker resolves the password on first rendering, and a retry reuses any archived bytes.
5. Use the `AdminDashboard` output to test login, denial for a nonmember, approvals and both preset and custom rejections. Verify persisted records, individual deliveries, S3 MIME archives and reminder cancellation using synthetic requests. The Cognito session uses secure cookies and requires HTTPS.
6. Set the static site's `FORM_ENDPOINT` to the complete `FormEndpoint` output (ends in `/requests`) when the staging acceptance checks pass. That site is built in its own checkout.

## Environment

| Name | Purpose |
|---|---|
| `OP_BYPASS_AWS` | Tells compatible shell wrappers to skip the 1Password access-key picker in this directory |
| `AWS_PROFILE`, `AWS_CONFIG_FILE` | Select the signup profile and its private configuration |
| `AWS_SHARED_CREDENTIALS_FILE`, `AWS_EC2_METADATA_DISABLED` | Ignore the shared credentials file and EC2 metadata for operator commands |
| `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS` | Keep operator commands on AWS endpoints even when the shell has local emulator URLs |
| `AWS_DEFAULT_PROFILE`, `AWS_REGION`, `AWS_DEFAULT_REGION` | Cleared by direnv so the signup profile determines the region and account |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, `AWS_SECURITY_TOKEN` | Inherited credentials cleared on entry |
| `AWS_ROLE_ARN`, `AWS_ROLE_SESSION_NAME`, `AWS_WEB_IDENTITY_TOKEN_FILE`, `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI`, `AWS_CONTAINER_CREDENTIALS_FULL_URI` | Inherited role and container credential sources cleared on entry |
| `PYTHON_BOOT`, `PYTHON` | Python used to create the environment/package wheels, and interpreter used for local tests |
| `DYNAMODB_JAR`, `MINIO_BIN` | Local integration-test executables |
| `CHROME_BIN` | Installed Chrome executable for the browser check (optional when Playwright Chromium is installed) |
| `AWS_ENDPOINT_URL_DYNAMODB`, `AWS_DEFAULT_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Local endpoint, region and synthetic credentials scoped to the browser test |
| `ARTIFACTS_DIR` | Output directory supplied by SAM to the packaging Makefile |
| `FORM_ORIGINS`, `DAILY_LIMIT` | Allowed form origins and UTC daily quota |
| `ADMIN_URL` | HTTPS API origin serving the dashboard and Cognito callbacks |
| `POOL_ID`, `CLIENT_ID`, `COGNITO_URL` | Cognito pool, OAuth app client and hosted login origin |
| `REQUEST_TABLE`, `PASSWORD_TABLE` | DynamoDB request/mail table and separate password table |
| `ARCHIVE_BUCKET`, `SES_SENDER` | Private archive/template bucket and verified outgoing sender |
| `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD` | Disposable MinIO process credentials supplied by the test fixture |

Production configuration, template contents, passwords, submitted forms, recipient addresses and archived messages stay outside the source tree.

## Website integration and history

The `form/` directory contains the Zola template, public JavaScript and contact setting used by the local preview. The website currently embeds the same template and script on its existing contact page. When changing the form, update the website integration and run both projects’ checks.

The `historical/` directory preserves the earlier SMTP prototype, its tests and its design notes from the website migration. The supported SES workflow and deployment instructions are above.

# Solution-request service plan

Status: requirements recorded; the approval workflow is not implemented or
deployed. This plan extends the existing Lambda/DynamoDB/SMTP submission prototype.
The agreed target uses Lambda, DynamoDB, SES, administrator authentication, a
private S3 email archive, and an administrator dashboard. The public site remains
static and can be hosted independently of the API.

Confirmed decisions: administrators use Cognito username/password accounts with
an explicit administrator allowlist; reminders go to administrators only; only
outgoing service email is archived. Form submissions are stored in DynamoDB.
Disable public administrator registration and provision only approved accounts.

## Request and decision workflow

1. Accept and validate the public form, persist the request, and queue an
   acknowledgment and administrator notification. An email address must be valid,
   but a consumer-domain address must reach human review: not every eligible
   applicant has a university address. Remove the prototype's consumer-domain ban.
2. Notifications contain links to review, approve, and use either preset rejection
   reason. Every request view and action requires an authenticated, authorized
   administrator. A link identifies a request/action; possession never grants
   administrator access. Preserve the intended destination through sign-in.
3. Make decisions through authenticated buttons. Opening a link with GET is
   read-only. On the request page, either preset rejection takes one button press:
   - “Please ask your faculty advisor to request the solutions.”
   - “Please use your university email address.”
   Provide an approval button and a custom-rejection action that requires a reason.
4. Record the decision, acting administrator, timestamp, reason, and selected
   message/template version. Approval queues the solution response. Rejection
   queues an email to the applicant containing the reason. The two preset reasons
   are human choices, not automatic eligibility rules.
5. Keep the decision state (`pending`, `approved`, `rejected`) separate from email
   sending and delivery states. Conditional updates prevent competing reviewers
   from deciding the same pending request twice. Retain the request's history.

The existing complete response template is held in a private operational account.
Confirm its access method with the maintainers, then retrieve that approved
template into private storage rather than rewriting it or copying it into Git.
Its contents include the solution information and password. The existing
“Obtaining Solutions” page says the encrypted packets share one password.

Proposed storage: keep a versioned template with a password placeholder in the
private admin S3 bucket, and resolve the password server-side from a standard
Parameter Store `SecureString`. The same private admin bucket can hold the email
archive. Alternatively, keeping the complete original template, including the
password, in a tightly restricted private S3 object is valid and requires no
separate secret store. The final storage choice remains open.

A nonsecret template could be public, but the existing complete template must
not be copied into the public website bucket or build. Private archived approval
emails also contain the rendered password and need the same access protection.
Keep secret values outside public JavaScript and the repository.

Storage pricing checked 2026-11-29:

- [Secrets Manager](https://aws.amazon.com/secrets-manager/pricing/) lists
  $0.40 per secret/month plus $0.05 per 10,000 API calls. One secret is about
  $4.80/year before API calls and any other applicable charges.
- [Parameter Store](https://aws.amazon.com/systems-manager/pricing/) standard
  parameters and standard-throughput API interactions have no additional charge.
  `SecureString` uses KMS; KMS request charges can apply. The AWS-managed `aws/ssm`
  key avoids a customer-managed key's monthly storage fee, and eligible KMS
  requests have an account-wide 20,000-request monthly free allowance. See
  [KMS pricing](https://aws.amazon.com/kms/pricing/).

## Three-day reminders

While a request is pending, send another notification to administrators only
every 72 hours. Start the first reminder 72 hours after
submission; subsequent reminders are due 72 hours after the previous successful
reminder submission to SES. Continue until approval or rejection.
Pending requests must remain stored until decided; the prototype's 365-day TTL
must not silently expire an undecided request.

Use a scheduled Lambda to process due reminders, checking the current decision
before dispatch. Use conditional claims to prevent duplicate processing by
overlapping runs. Show failed or uncertain attempts to administrators; a failed
notification must not discard the request or silently stop tracking it. Cancel
future reminders when a decision is recorded. A message already submitted to SES
may still arrive after that decision.

## Administrator dashboard and statistics

Show pending requests with their full submitted details, age, reminder history,
and the same approval, preset-rejection, and custom-rejection buttons. Also expose
approved/rejected history and email failures or uncertain outcomes. Authorization
must protect the API and archived messages as well as the dashboard page.

Default statistics: request volume over time, pending count and age, approvals,
rejections by reason, decision turnaround, reminders, email failures, and claimed
undergraduate/graduate counts on approved requests. Distinguish SES acceptance
from confirmed delivery; delivery/bounce statistics require provider events.

## Email archive

All service-generated email uses one shared sending path: acknowledgments,
administrator notifications, reminders, solution responses, and rejections.
Follow the E11 archive-before-send pattern checked in
`etc/e11-cli/e11/email_archive.py` and `e11_common.send_email2`:

- Serialize the complete MIME message, including Date and Message-ID.
- Reserve a stable internal applicant ID and unique timestamp; archive at
  `email/{user_id}/{timestamp}.eml` in this project's private S3 bucket, with
  DynamoDB `email#<timestamp>` metadata and a link to the solution-request ID.
  Applicants do not need login accounts for an internal applicant ID to exist.
- Archive before submission to SES. An archive failure prevents sending. Adapt
  recipient checks to allow the configured administrators and the applicant.
- Record accepted, failed, and uncertain submission outcomes. An ambiguous SES
  result is `unknown` and is not automatically resubmitted; stable identifiers do
  not guarantee duplicate prevention at the email provider.
- Display request-associated message history to authorized administrators. Keep
  private archive objects out of the public website bucket and publication build.

Archive outgoing service email only. No incoming-email ingestion is required.
The submitted form data lives in DynamoDB; it is not an incoming email message.

## Implementation and acceptance

Extend the request data and authenticated decision API, replace SMTP with SES,
add the shared S3 archive, and then implement the dashboard and reminder worker.
Keep the static form usable only after its deployed API is verified. SES sender
verification, production access, the AWS account/region, administrator access,
and private archive configuration must be established before live operation.

Use Make targets for substantive validation with DynamoDB Local and MinIO.
Cover unauthorized actions, consumer-email acceptance, both preset rejections,
custom reasons, concurrent decisions, reminder cancellation, archive failure,
duplicate processing, and ambiguous sends. Verify actual deployed authentication,
scheduled invocation, S3 archive access, and email receipt before enabling the
public form. Local validation does not establish those live behaviors.

## Open decisions

1. Initial administrator email addresses for Cognito provisioning and the allowlist.
2. Access method for the existing private template; its contents have not been
   retrieved or copied into this repository.
3. Final template/password storage choice: private S3 complete template, or private
   S3 template plus Parameter Store `SecureString` (recommended). Secrets Manager
   remains an alternative if its additional features are wanted.

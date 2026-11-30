# AWS resources

The project's S3 bucket, SQS queues, ECR repository, EC2 worker and Cognito user pool: what exists, how code should use them, and every setting with the reason for it. This is the single source of truth. If you change something in the console, update this file in the same PR.

## Quick info

| | |
|---|---|
| Account | `850870347029`. Sign in as your own IAM user (`aws login --profile my-profile`), never root. |
| Region | **`us-east-1`**. Team IAM policies only allow SQS, EC2, RDS, Cognito and Logs there. |
| Bucket | `transcoding-titans-media-850870347029-us-east-1-an` |
| Job queue | `https://sqs.us-east-1.amazonaws.com/850870347029/transcoding-titans-jobs` |
| Dead-letter queue | `arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs-dlq` |
| Results queue | `https://sqs.us-east-1.amazonaws.com/850870347029/transcoding-titans-results` (workers → API) |
| Worker image | `850870347029.dkr.ecr.us-east-1.amazonaws.com/transcoding-titans-worker` (ECR, tag = git commit) |
| Worker instance | `i-0c27fd1326d1b9c2b` (`t4g.large`), from launch template `transcoding-titans-worker-template`. Shell access through Session Manager only. |
| User pool | `us-east-1_ykiHRApQj` ("User pool - 5roma9"), app client `transcoding-titans-web` (`36eotca2knemj5q1sddj7suvhl`), login at `https://us-east-1ykihrapqj.auth.us-east-1.amazoncognito.com` |
| Naming | Every resource starts with `transcoding-titans-`. IAM only allows that prefix. |
| Tag | `Project = TranscodingTitans` on everything. The exact value is required to create EC2, RDS and Cognito resources. |

Created 2026-11-11 by Eli and verified. **Open item:** the bucket's `abort-incomplete-multipart` lifecycle rule hasn't been added yet.

Check access and settings (read-only; prints a `WARNING` for anything that doesn't match this file). Replace `my-profile` with your AWS CLI profile name; the README has Windows versions:

```bash
AWS_PROFILE=my-profile S3_BUCKET=transcoding-titans-media-850870347029-us-east-1-an \
  SQS_QUEUE_URL=https://sqs.us-east-1.amazonaws.com/850870347029/transcoding-titans-jobs \
  uv run python scripts/check_aws.py
```

In the console, switch to **US East (N. Virginia)**. Members don't have `s3:ListAllMyBuckets` or `sqs:ListQueues`, so lists may be empty or say "Access denied". Open resources by searching for their name.

## Rules for code

- **Credentials:** use the default boto3 chain. Locally that's your `aws login` profile; on AWS it's an IAM role. Never use access keys. The worker's EC2 role must be named `transcoding-titans-ec2-worker-role`, the only role members can pass to EC2.
- **Object keys:** `uploads/<userId>/<uploadId>.mp4` for raw uploads, and `outputs/<userId>/<jobId>/video_<res>.mp4`, `…_transcript.json`, `…_transcript.srt` for results. `userId` is the Cognito `sub`. All S3 calls are in `api/storage.py`.
- **Uploads:** the browser POSTs straight to S3 with a presigned POST. Its conditions must enforce the exact key, `Content-Type: video/mp4`, and `content-length-range` up to `MAX_UPLOAD_BYTES`. The bucket can't enforce these itself.
- **Downloads:** presigned GET URLs only. Refuse to sign once a job is past `expiresAt`, because lifecycle deletion can lag by up to a day.
- **Workers** (`worker/main.py`):
  - Long-poll with `WaitTimeSeconds=20`, one job at a time.
  - **Idempotent**: a standard queue can deliver the same `jobId` twice. A repeat run writes the same keys, and the API ignores results for finished jobs.
  - Extend the message's visibility every 10 minutes while a job runs, since the 1-hour timeout can run out on a 2-hour video.
  - Report `started` and the result on the results queue, then delete the job message. Malformed job messages are left alone so they land in the DLQ.
  - **No database access.** Workers handle untrusted video, so they only get S3 and SQS. The API applies their reports, only moves jobs forward, and rejects result keys outside the job's `outputs/<userId>/<jobId>/` folder.
- **Retention** is handled by the lifecycle rules. Don't write cleanup code.
- **Per-user limits** (`api/config.py`): at most `MAX_ACTIVE_JOBS` (3) queued or processing and `MAX_UPLOADS_PER_DAY` (20) per user, checked atomically, answered with 429. One account can't flood the queue or run up S3 and EC2 costs.
- **Auth:** users sign in on Cognito's managed login page; our login form never sees a password. The API owns the whole OAuth flow (see [Cognito user pool](#cognito-user-pool)). Every endpoint gets the user from the session, and a job's owner is the user's Cognito `sub`.

## S3 bucket

| Setting | Value | Why |
|---|---|---|
| Namespace | Account Regional (`-850870347029-us-east-1-an` suffix) | No other account can ever claim this name, even after the bucket is deleted. |
| Object Ownership | ACLs disabled | Access is decided only by IAM and the bucket policy, never by legacy ACLs. |
| Block Public Access | All four on | Nothing is public; users only get presigned URLs. |
| Versioning | Off | Deleted and expired files would otherwise linger as hidden versions. |
| Encryption | SSE-S3 | Encrypted at rest for free. SSE-KMS would add key-usage logs at about $1/month plus `kms:` permissions on every role. |
| Bucket policy | Deny non-TLS requests and TLS older than 1.2 | Encryption in transit. Only denies; grants nothing. |
| CORS | `POST` from `http://localhost:5173` | Lets the browser's upload `fetch` read S3's response. Add the deployed `https://` origin later, never `*`. |
| Lifecycle | `uploads/` 1 day, `outputs/` 7 days, incomplete multipart uploads 1 day | Uploads are only needed until the job runs. 7 days matches `RETENTION_DAYS` ("Expires in N days"). |
| Object Lock, website hosting | Off | Object Lock blocks expiry, and website hosting needs public access. |

<details>
<summary>Bucket policy and CORS JSON</summary>

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "DenyInsecureTransport",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "s3:*",
      "Resource": [
        "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an",
        "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/*"
      ],
      "Condition": { "Bool": { "aws:SecureTransport": "false" } }
    },
    {
      "Sid": "DenyOldTls",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "s3:*",
      "Resource": [
        "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an",
        "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/*"
      ],
      "Condition": { "NumericLessThan": { "s3:TlsVersion": "1.2" } }
    }
  ]
}
```

```json
[{ "AllowedOrigins": ["http://localhost:5173"], "AllowedMethods": ["POST"], "MaxAgeSeconds": 3000 }]
```

</details>

## SQS queues

Both are **standard** queues with SSE-SQS encryption, 20 s long polling, no delivery delay and the default max message size.

| Setting | `transcoding-titans-jobs` | `transcoding-titans-jobs-dlq` | Why |
|---|---|---|---|
| Visibility timeout | 1 hour | 30 s | Hides a job while a worker runs it. The DLQ isn't consumed by workers. |
| Retention | 1 day | 14 days | Jobs are stale once their upload expires. The DLQ must outlast the source queue, because message age counts from the original send. |
| Dead-letter queue | DLQ after **3** receives | n/a | Stop retrying a job that keeps failing. |
| Redrive allow policy | n/a | Only `transcoding-titans-jobs` | Other queues can't use our DLQ. |
| Access policy | Owner account + deny non-TLS + **who may send and receive** (below) | Owner account + deny non-TLS | Each user or role still needs its own IAM permission; no other account gets access. |

**`transcoding-titans-results`** (workers → API) is also standard, SSE-SQS, 20 s long polling and its own access policy (below). Visibility timeout **60 s** (the API applies a report in milliseconds), retention **4 days** (reports wait out an API outage over a weekend), **no DLQ** (the API drops malformed reports itself; a failed database write is retried).

**Who may send and receive** (added 2026-11-30). Deny statements in the two queues' access policies, on top of IAM. "People" means our IAM users (the API runs as each developer's login) and root:

| Queue | Send | Receive / delete |
|---|---|---|
| `transcoding-titans-jobs` | People only | Worker role and people |
| `transcoding-titans-results` | Worker role and people | People only |

So a compromised worker can't create jobs (making other workers do its work) or read and delete reports (hiding results), and no other role in the account can touch either message flow. People can still run a local worker for testing. The worker role's ARN must match exactly: `arn:aws:iam::850870347029:role/transcoding-titans-ec2-worker-role`.

<details>
<summary>Job queue access policy JSON</summary>

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "OwnerAccount",
      "Effect": "Allow",
      "Principal": {
        "AWS": "850870347029"
      },
      "Action": "sqs:*",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs"
    },
    {
      "Sid": "DenyInsecureTransport",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "sqs:*",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs",
      "Condition": {
        "Bool": {
          "aws:SecureTransport": "false"
        }
      }
    },
    {
      "Sid": "OnlyPeopleSendJobs",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "sqs:SendMessage",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs",
      "Condition": {
        "ArnNotLike": {
          "aws:PrincipalArn": [
            "arn:aws:iam::850870347029:user/*",
            "arn:aws:iam::850870347029:root"
          ]
        }
      }
    },
    {
      "Sid": "OnlyWorkersAndPeopleTakeJobs",
      "Effect": "Deny",
      "Principal": "*",
      "Action": [
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:ChangeMessageVisibility"
      ],
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs",
      "Condition": {
        "ArnNotLike": {
          "aws:PrincipalArn": [
            "arn:aws:iam::850870347029:user/*",
            "arn:aws:iam::850870347029:root",
            "arn:aws:iam::850870347029:role/transcoding-titans-ec2-worker-role"
          ]
        }
      }
    }
  ]
}
```

</details>

<details>
<summary>Results queue access policy JSON</summary>

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "OwnerAccount",
      "Effect": "Allow",
      "Principal": {
        "AWS": "850870347029"
      },
      "Action": "sqs:*",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-results"
    },
    {
      "Sid": "DenyInsecureTransport",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "sqs:*",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-results",
      "Condition": {
        "Bool": {
          "aws:SecureTransport": "false"
        }
      }
    },
    {
      "Sid": "OnlyWorkersAndPeopleSendReports",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "sqs:SendMessage",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-results",
      "Condition": {
        "ArnNotLike": {
          "aws:PrincipalArn": [
            "arn:aws:iam::850870347029:user/*",
            "arn:aws:iam::850870347029:root",
            "arn:aws:iam::850870347029:role/transcoding-titans-ec2-worker-role"
          ]
        }
      }
    },
    {
      "Sid": "OnlyPeopleReadReports",
      "Effect": "Deny",
      "Principal": "*",
      "Action": [
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:ChangeMessageVisibility"
      ],
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-results",
      "Condition": {
        "ArnNotLike": {
          "aws:PrincipalArn": [
            "arn:aws:iam::850870347029:user/*",
            "arn:aws:iam::850870347029:root"
          ]
        }
      }
    }
  ]
}
```

</details>

<details>
<summary>DLQ access policy JSON</summary>

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "OwnerAccount",
      "Effect": "Allow",
      "Principal": { "AWS": "850870347029" },
      "Action": "sqs:*",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs-dlq"
    },
    {
      "Sid": "DenyInsecureTransport",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "sqs:*",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs-dlq",
      "Condition": { "Bool": { "aws:SecureTransport": "false" } }
    }
  ]
}
```

</details>

To recreate a queue in the console: create the DLQ first, then the job queue pointing at it, then edit the DLQ to set its redrive allow policy.

## ECR repository

`transcoding-titans-worker` holds the worker's Docker image (`Dockerfile` at the repo root). Created 2026-11-29 in the console.

| Setting | Value | Why |
|---|---|---|
| Visibility | Private, no repository policy | Only IAM users and roles in our account can pull. |
| Tag mutability | Immutable, no exclusions | A pushed tag can never be swapped for a different image. |
| Encryption | AES-256 | Free. Can't be changed after creation. |
| Scan on push | On (basic scanning) | Every image is checked for known CVEs. Members can't read the registry-wide setting; check results on the image. |
| Lifecycle | Untagged images expire after 1 day; keep only the last 5 | Keeps storage costs low. |
| Tag | `Project = TranscodingTitans` | Added after creation (the create page has no tags field). |

**The image:** the locked dependencies from `uv.lock`, FFmpeg, the Whisper model baked in (`HF_HUB_OFFLINE=1`, so nothing downloads at runtime), and only the worker's code plus `api/schemas.py`. It runs as a non-root user and can't modify its own code. `.dockerignore` is an allow-list, so `.env` can never get into it. Run it with `--read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges`.

**Push** (commit first: the tag is the commit hash, and tags can't be reused). `--provenance=false` pushes one tagged image instead of an index plus untagged parts that the untagged rule could expire:

```bash
aws ecr get-login-password --profile my-profile --region us-east-1 | docker login --username AWS --password-stdin 850870347029.dkr.ecr.us-east-1.amazonaws.com
docker build --platform linux/arm64 --provenance=false -t 850870347029.dkr.ecr.us-east-1.amazonaws.com/transcoding-titans-worker:$(git rev-parse --short HEAD) .
docker push 850870347029.dkr.ecr.us-east-1.amazonaws.com/transcoding-titans-worker:$(git rev-parse --short HEAD)
```

**Scan results** (first image, `dffefd0`, 2026-11-29): 1 critical, 14 high, 24 medium, 2 low, all in Debian system libraries that FFmpeg depends on (`tiff`, `libxml2`, `cjson`, `expat`), none in our code or Python packages. Debian had no fix for the flagged ones yet, so a rebuild doesn't clear them. Accepted for now because they're hard to reach: the worker only lets FFmpeg read local MP4 files (`-f mp4 -protocol_whitelist file`), so the XML and TIFF parsers never see user input, and the container is non-root, read-only and capability-free, with an IAM role limited to S3 and SQS. The `Dockerfile` runs `apt-get upgrade`, so rebuilding picks up fixes as Debian releases them.

arm64 because the workers run on Graviton instances (cheaper than x86). Add `--build-arg WHISPER_MODEL=small.en` for a smaller, faster image; the default is `medium.en`.

## EC2 worker

One always-on instance runs the worker container. It has no inbound access at all: it only makes outbound HTTPS calls to SQS, S3 and ECR. Launched 2026-11-30 from the launch template `transcoding-titans-worker-template`, whose user data is `ec2/user-data.sh`. Verified the same day: a real job went upload → SQS → EC2 → S3 → results queue → Library, and a fake MP4 failed cleanly.

| Setting | Value | Why |
|---|---|---|
| Instance type | `t4g.large` (arm64 Graviton, 2 vCPU, 8 GB) | Graviton is cheaper than x86 and matches the arm64 image. 8 GB fits the `medium.en` model plus the in-memory `/tmp`. |
| AMI | Amazon Linux 2023 (arm64) | Comes with the SSM agent; Docker is installed by the user data. |
| IAM | Instance profile `transcoding-titans-ec2-worker-role` | Temporary credentials from the role; no keys on the machine. |
| Key pair | None | No SSH. Shell access is Session Manager only. |
| Security group | `transcoding-titans-worker-sg`: **no inbound rules**, outbound TCP 443 only | Nothing can connect in. |
| Public IP | Yes | Needed for outbound traffic, since there's no NAT gateway. Nothing can use it to connect in. |
| Instance metadata | IMDSv2 required, hop limit 2 | IMDSv2 blocks the old SSRF credential-theft trick. Hop limit 2 lets the Docker container reach the role's credentials. |
| Disk | 30 GB gp3, encrypted | |

**The container** (`ec2/user-data.sh`): pinned image tag (not `latest`), `--read-only` with a 4 GB `noexec` `/tmp`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit 256`, log rotation, and `--restart unless-stopped`, so it comes back after a crash or reboot. Bucket and queue URLs are environment variables, never part of the job message.

**Check on it:** EC2 → the instance → **Connect → Session Manager**, then:

```bash
sudo docker ps --filter name=transcoding-titans-worker
sudo docker logs --tail 50 transcoding-titans-worker
```

**Deploy a new worker version:**
1. Commit, then build and push a new tag (see [ECR repository](#ecr-repository)).
2. Change `IMAGE_URI` in `ec2/user-data.sh` to the new tag, and update the launch template's user data with it (new template version).
3. Launch a new instance from the new version, check its logs, then terminate the old one. Running both for a few minutes is safe: jobs are idempotent.

**Open items:**
- The instance has no `Name` or `Project` tag. Add `Project = TranscodingTitans` and `Name = transcoding-titans-worker` to the launch template's resource tags.
- Members can't read IAM roles or Session Manager status, so the role's policies haven't been checked against [App IAM roles](#app-iam-roles). The working job shows S3 and SQS access is in place.
- The user data now logs out of ECR after pulling, so the token isn't left on disk. Running instances keep the old setup until relaunched from a new template version.

## Monitoring

**Stuck jobs (in place):** if a job never finishes (for example it went to the DLQ), `GET /jobs` marks it failed once it's older than `STALE_JOB_HOURS` (12 h). The longest allowed video is 2 hours, so a real job is always done by then.

**Planned, not set up yet** (waiting on root for the role's logs permission): send worker logs to CloudWatch Logs with Docker's `awslogs` driver, so logs survive the instance and can be searched and alarmed on. In `ec2/user-data.sh`, replace the three `json-file` log lines with `--log-driver awslogs --log-opt awslogs-region="$AWS_REGION" --log-opt awslogs-group=transcoding-titans-worker --log-opt awslogs-create-group=false --log-opt mode=non-blocking`.

| Setting | Value | Why |
|---|---|---|
| Log group | `transcoding-titans-worker`, created in the console | The user data doesn't create it (`awslogs-create-group=false`), so the role needs no create permission. |
| Retention | 30 days | Logs don't pile up forever. |
| Tag | `Project = TranscodingTitans` | |
| Worker role | `logs:CreateLogStream` and `logs:PutLogEvents` on this group only (in the worker policy below) | |

**Order matters:** create the log group and add the role's logs permissions **before** launching from the new template. If Docker can't write to the group, the container won't start.

**Alarms (planned)** (CloudWatch → Alarms; members can create these, but email needs SNS, which only root can allow; the third needs the log group):

| Alarm | Metric | Threshold | Catches |
|---|---|---|---|
| `transcoding-titans-dlq-not-empty` | SQS `ApproximateNumberOfMessagesVisible`, queue `transcoding-titans-jobs-dlq` | ≥ 1 for 1 period of 5 min | Jobs that crashed a worker 3 times, or malformed or forged job messages |
| `transcoding-titans-jobs-waiting` | SQS `ApproximateAgeOfOldestMessage`, queue `transcoding-titans-jobs` | ≥ 1800 s for 1 period of 5 min | The worker is down or stuck (jobs waiting over 30 min) |
| `transcoding-titans-worker-errors` | Metric filter on the log group: pattern `ERROR`, metric `WorkerErrors` in namespace `TranscodingTitans` | ≥ 1 for 1 period of 5 min | Worker exceptions (`log.exception`), e.g. permission or S3 errors |

## Cognito user pool

Created 2026-11-14 in the console and verified (every setting read back; the login page loads). Sign-up, sign-in, password reset and MFA all happen on Cognito's **managed login** pages, so passwords never reach our code. The API is a confidential OAuth client: it runs the authorization code flow with PKCE, `state` and `nonce`, then keeps its own session.

**Login flow:**
1. The browser opens `GET /auth/login` (or `/auth/signup`) on the API.
2. The API redirects to managed login. It stores `state`, `nonce` and the PKCE verifier in a short-lived httpOnly cookie.
3. Cognito redirects back to `GET /auth/callback`. The API checks `state`, exchanges the code using the client secret and PKCE verifier, and validates the ID token (signature via JWKS, `iss`, `aud`, `token_use`, `exp`, `nonce`).
4. The API creates a server-side session (random ID, `sub` and email, 8-hour expiry) and sets an httpOnly, Secure, `SameSite=Lax` cookie. It then redirects to the frontend.
5. **Logout:** the API deletes the session, clears the cookie and redirects to Cognito's `/logout`, which ends the managed login session too.

The API discards Cognito's tokens after login; its own session is what counts. The flow cookies must be `SameSite=Lax`, not `Strict`, because the callback is a cross-site redirect from Cognito's domain.

### Settings

| Setting | Value | Why |
|---|---|---|
| Feature plan | Essentials (the default) | Required for managed login. Plus adds threat protection (compromised-password checks, adaptive MFA) at a per-user cost; optional upgrade. |
| Sign-in identifier | Email, case-insensitive | Simple for users. **Can't be changed after creation.** |
| Self-registration | On, email required and auto-verified | Anyone can sign up, but must prove they own the email. Email is the only attribute collected (minimal personal data). |
| Email changes | Keep the old email active until the new one is verified | Stops an account being moved to an unverified address. |
| Password policy | 12+ characters, upper, lower, number and symbol; the last 5 passwords can't be reused | Strong passwords. Cognito does the hashing and lockout. |
| MFA | **Required**, authenticator app (TOTP) only | Protects accounts even if a password leaks. No SMS: it costs money and is open to SIM-swap attacks. Managed login walks users through setup. |
| Account recovery | Verified email only | No SMS. |
| Email sending | Cognito default | Free, about 50 emails/day; enough for class. Production would use SES. |
| Deletion protection | Active | The pool can't be deleted by accident, which would delete every account. |
| Domain | Cognito prefix `us-east-1ykihrapqj` (picked by the console), managed login (v2) with the default style | The hosted login and sign-up pages. |
| App client | `transcoding-titans-web`, **with** a client secret | Confidential client: only the API ever holds the secret. It never goes in the frontend or git. |
| OAuth | Authorization code grant only; scopes `openid email`; Cognito as the only identity provider | No implicit grant (it puts tokens in URLs). No `profile` or `aws.cognito.signin.user.admin` scopes (least privilege). |
| Callback / sign-out URLs | `http://localhost:8000/auth/callback` / `http://localhost:5173/` | Must match exactly. Add the deployed `https://` URLs later. |
| Auth flows | SRP and refresh only | Never `USER_PASSWORD_AUTH`/`ADMIN_USER_PASSWORD_AUTH`, which send raw passwords to the API. |
| Prevent user existence errors | On | Login errors don't reveal whether an email is registered. |
| Token validity | Access and ID tokens 60 min, refresh token 60 min (the minimum); token revocation on | The API only uses the ID token once at login, so short lifetimes limit any leak. |

**How it was created:** with the console's "Set up resources for your application" wizard (Traditional web application, email sign-in, self-registration). The settings above were then applied in the console. Two things to know if you ever redo it:

- **Tags:** the wizard can't add tags, and members can only manage pools tagged `Project=TranscodingTitans`. Root added the tag after creation.
- **Managed login version:** the console couldn't switch the domain to managed login, because members lack `DescribeUserPoolDomain`. It was switched with `aws cognito-idp update-user-pool-domain --managed-login-version 2`.

**API configuration**, in the repo root's `.env` (gitignored; never prefix these with `VITE_`). The IDs aren't secret. **The client secret is:** get it from App clients → `transcoding-titans-web` → Show client secret, or from a teammate privately. Never put it in chat or git. On AWS, read it from a secret store.

```
COGNITO_USER_POOL_ID=us-east-1_ykiHRApQj
COGNITO_CLIENT_ID=36eotca2knemj5q1sddj7suvhl
COGNITO_DOMAIN=https://us-east-1ykihrapqj.auth.us-east-1.amazoncognito.com
COGNITO_CLIENT_SECRET=
```

## App IAM roles

Least-privilege policies. **The worker role exists** (created by a teammate for the EC2 worker; members can't read it to confirm its contents). It also needs ECR pull for `transcoding-titans-worker` (`ecr:GetAuthorizationToken`, `ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer`) and the AWS managed policy `AmazonSSMManagedInstanceCore` for Session Manager. **The API role isn't needed** while the API runs on laptops with each developer's own login; it's here in case the API moves to AWS.

<details>
<summary>API role: presign uploads/downloads, check objects exist, delete job files, enqueue jobs, read worker reports</summary>

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Sid": "PresignUploads", "Effect": "Allow", "Action": "s3:PutObject",
      "Resource": "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/uploads/*" },
    { "Sid": "PresignDownloadsAndHead", "Effect": "Allow", "Action": "s3:GetObject",
      "Resource": [
        "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/uploads/*",
        "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/outputs/*"
      ] },
    { "Sid": "DeleteJobFiles", "Effect": "Allow", "Action": "s3:DeleteObject",
      "Resource": [
        "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/uploads/*",
        "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/outputs/*"
      ] },
    { "Sid": "EnqueueJobs", "Effect": "Allow", "Action": "sqs:SendMessage",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs" },
    { "Sid": "ReadReports", "Effect": "Allow", "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage"],
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-results" }
  ]
}
```

</details>

<details>
<summary>Worker role (<code>transcoding-titans-ec2-worker-role</code>): read uploads, write outputs, process the queue, send reports</summary>

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Sid": "ReadUploads", "Effect": "Allow", "Action": "s3:GetObject",
      "Resource": "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/uploads/*" },
    { "Sid": "WriteOutputs", "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:AbortMultipartUpload"],
      "Resource": "arn:aws:s3:::transcoding-titans-media-850870347029-us-east-1-an/outputs/*" },
    { "Sid": "ProcessJobs", "Effect": "Allow",
      "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"],
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-jobs" },
    { "Sid": "SendReports", "Effect": "Allow", "Action": "sqs:SendMessage",
      "Resource": "arn:aws:sqs:us-east-1:850870347029:transcoding-titans-results" },
    { "Sid": "WriteLogsPlanned", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
      "Resource": "arn:aws:logs:us-east-1:850870347029:log-group:transcoding-titans-worker:*" }
  ]
}
```

</details>

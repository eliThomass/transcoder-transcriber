"""RDS persistence for the small job-request summaries shown in Library history.

Authentication, uploads, and job processing state continue to use api.db's SQLite DB.
"""
from contextlib import closing
from pathlib import Path
from typing import Any

import boto3
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from api.config import (
    RDS_SUMMARY_CA_BUNDLE,
    RDS_SUMMARY_DATABASE,
    RDS_SUMMARY_HOST,
    RDS_SUMMARY_PORT,
    RDS_SUMMARY_REGION,
    RDS_SUMMARY_USERNAME,
)


def is_configured() -> bool:
    return bool(RDS_SUMMARY_HOST)


def _connect() -> psycopg.Connection:
    if not RDS_SUMMARY_DATABASE:
        raise RuntimeError("RDS_SUMMARY_DATABASE must be set to the PostgreSQL database name")
    if not RDS_SUMMARY_CA_BUNDLE:
        raise RuntimeError("RDS_SUMMARY_CA_BUNDLE must point to the Amazon RDS CA bundle")
    ca_bundle = Path(RDS_SUMMARY_CA_BUNDLE)
    if not ca_bundle.is_file():
        raise RuntimeError(f"RDS CA bundle not found: {ca_bundle}")

    # Use a short-lived IAM DB token. Credentials come from the normal boto3 chain
    # (AWS profile locally, instance role on AWS); no long-lived key or DB password.
    aws_session = boto3.Session(region_name=RDS_SUMMARY_REGION)
    token = aws_session.client("rds").generate_db_auth_token(
        DBHostname=RDS_SUMMARY_HOST,
        Port=RDS_SUMMARY_PORT,
        DBUsername=RDS_SUMMARY_USERNAME,
        Region=RDS_SUMMARY_REGION,
    )
    return psycopg.connect(
        host=RDS_SUMMARY_HOST,
        port=RDS_SUMMARY_PORT,
        dbname=RDS_SUMMARY_DATABASE,
        user=RDS_SUMMARY_USERNAME,
        password=token,
        sslmode="verify-full",
        sslrootcert=str(ca_bundle),
        connect_timeout=10,
        row_factory=dict_row,
        autocommit=True,
    )


def init_db() -> None:
    """Create the one RDS table used for request-summary history, when configured."""
    if not is_configured():
        return
    with closing(_connect()) as conn, conn.transaction():
        conn.execute(
            """CREATE TABLE IF NOT EXISTS job_history.job_request_summaries (
                   job_id TEXT PRIMARY KEY,
                   user_id TEXT NOT NULL,
                   requested_at TEXT NOT NULL,
                   summary JSONB NOT NULL
               )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS job_request_summaries_user_time_idx "
            "ON job_history.job_request_summaries (user_id, requested_at DESC)"
        )


def save_summary(
    job_id: str,
    user_id: str,
    requested_at: str,
    summary: dict[str, Any],
) -> None:
    """Persist one request summary. The server supplies identity and job ID."""
    if not is_configured():
        return
    with closing(_connect()) as conn, conn.transaction():
        conn.execute(
            """INSERT INTO job_history.job_request_summaries (job_id, user_id, requested_at, summary)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (job_id) DO UPDATE SET
                   user_id = EXCLUDED.user_id,
                   requested_at = EXCLUDED.requested_at,
                   summary = EXCLUDED.summary""",
            (job_id, user_id, requested_at, Jsonb(summary)),
        )


def list_summaries_for_user(user_id: str) -> dict[str, dict[str, Any]]:
    """Read only this user's summaries, keyed by server-generated job ID."""
    if not is_configured():
        return {}
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT job_id, summary FROM job_history.job_request_summaries WHERE user_id = %s",
            (user_id,),
        ).fetchall()
    return {row["job_id"]: row["summary"] for row in rows}

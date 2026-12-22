"""Owner-local PostgreSQL archive operations. Only a verified manifest denotes a ready backup."""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import psycopg
from botocore.config import Config
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from psycopg.conninfo import conninfo_to_dict

OWNER = "application"
ENV = "VIAPOL"
DATABASE_ENV = "VIAPOL_DATABASE_URL"
BLOCK = 1024 * 1024


def load():
    with Path(__file__).with_name("backup.toml").open("rb") as source:
        cfg = tomllib.load(source)["backup"]
    cfg["endpoint"] = os.environ.get(f"{ENV}_BACKUP_ENDPOINT", os.environ.get("VIAPOL_MINIO_URL", cfg["endpoint"]))
    for field in ("bucket", "installation", "retention_days"):
        cfg[field] = os.environ.get(f"{ENV}_BACKUP_{field.upper()}", cfg[field])
    cfg["retention_days"] = int(cfg["retention_days"])
    if cfg["retention_days"] <= 0 or not cfg["installation"]:
        raise ValueError("Invalid backup configuration")
    return cfg


def s3_client(cfg):
    return boto3.client("s3", endpoint_url=cfg["endpoint"], region_name=cfg["region"],
                        aws_access_key_id=os.environ[f"{ENV}_BACKUP_ACCESS_KEY"],
                        aws_secret_access_key=os.environ[f"{ENV}_BACKUP_SECRET_KEY"],
                        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                                      connect_timeout=cfg["connect_timeout_seconds"],
                                      read_timeout=cfg["read_timeout_seconds"]))


def encryption_key():
    key = base64.b64decode(os.environ[f"{ENV}_BACKUP_ENCRYPTION_KEY"], validate=True)
    if len(key) != 32:
        raise ValueError("Invalid backup encryption key")
    return key


def database_env(dsn):
    # pg tools receive passwords through their environment, never in argv.
    env = os.environ.copy()
    sql_params = conninfo_to_dict(dsn)
    mapping = {item.keyword.decode(): item.envvar.decode()
               for item in psycopg.pq.Conninfo.get_defaults() if item.envvar}
    for key, value in sql_params.items():
        env[mapping[key]] = value
    return env


def digest(stream):
    checksum = hashlib.sha256()
    size = 0
    for block in iter(lambda: stream.read(BLOCK), b""):
        checksum.update(block)
        size += len(block)
    return checksum.hexdigest(), size


def manifest_key(ident):
    if not re.fullmatch("[a-f0-9]{64}", ident):
        raise ValueError("Invalid archive id")
    return f"backups/ready/{ident}.json"


def read_manifest(s3, bucket, ident):
    try:
        response = s3.get_object(Bucket=bucket, Key=manifest_key(ident))
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404", "NotFound"):
            return None
        raise
    with response["Body"] as stream:
        return json.load(stream)


def aad(cfg, ident):
    return json.dumps([OWNER, cfg["installation"], ident], separators=(",", ":")).encode()


def create(s3, cfg, operation):
    ident = hashlib.sha256(aad(cfg, operation)).hexdigest()
    bucket = cfg["bucket"]
    previous = read_manifest(s3, bucket, ident)
    if previous is not None:
        return {"archive_id": ident, "created": False}
    source = os.environ[DATABASE_ENV]
    snapshot_at = datetime.now(UTC).isoformat()
    with psycopg.connect(source) as db:
        pg_version, revision_table = db.execute(
            "SELECT current_setting('server_version'), to_regclass('alembic_version')"
        ).fetchone()
        revisions = [] if revision_table is None else [row[0] for row in db.execute("SELECT version_num FROM alembic_version ORDER BY version_num")]
    nonce = secrets.token_bytes(12)
    cipher = Cipher(algorithms.AES(encryption_key()), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(aad(cfg, ident))
    storage = "protected" if operation.startswith("before-schema-upgrade:") else "data"
    object_key = f"backups/{storage}/{ident}/{secrets.token_hex(16)}.pgdump.enc"
    with tempfile.TemporaryDirectory() as work:
        path = Path(work, "archive.enc")
        with (path.open("wb") as encrypted,
              subprocess.Popen(["pg_dump", "--format=custom", "--no-password",
                               "--exclude-schema=viapol_restore_state", "--exclude-table=*.viapol_installation_pending"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=database_env(source)) as proc):
            try:
                for block in iter(lambda: proc.stdout.read(BLOCK), b""):
                    encrypted.write(cipher.update(block))
                encrypted.write(cipher.finalize())
            finally:
                proc.stdout.close()
            if proc.wait():
                raise RuntimeError("pg_dump failed")
        with path.open("rb") as stream:
            checksum, size = digest(stream)
        s3.upload_file(str(path), bucket, object_key)
    response = s3.get_object(Bucket=bucket, Key=object_key)
    with response["Body"] as stream:
        remote_digest, remote_size = digest(stream)
    if remote_size != size or not hmac.compare_digest(remote_digest, checksum):
        raise ValueError("Object verification failed")
    manifest = {"version": 1, "owner": OWNER, "installation": cfg["installation"], "archive_id": ident,
                    "object_key": object_key, "sha256": checksum, "size": size, "nonce": nonce.hex(), "tag": cipher.tag.hex(),
                    "created_at": datetime.now(UTC).isoformat(), "snapshot_at": snapshot_at,
                    "postgres_version": pg_version, "schema_revisions": revisions}
    try:
        s3.put_object(Bucket=bucket, Key=manifest_key(ident), ContentType="application/json",
                      Body=json.dumps(manifest).encode(), IfNoneMatch="*")
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
            raise
        # A concurrent publisher won. Remove only this attempt's redundant dump.
        if read_manifest(s3, bucket, ident) is None:
            raise
        s3.delete_object(Bucket=bucket, Key=object_key)
        return {"archive_id": ident, "created": False}
    return {"archive_id": ident, "created": True}


def restore(s3, cfg, ident, target_env, *, planned=False):
    record = read_manifest(s3, cfg["bucket"], ident)
    if not record or (record["version"], record["owner"], record["installation"], record["archive_id"]) != (
        1, OWNER, cfg["installation"], ident
    ):
        raise ValueError("Invalid manifest")
    if not re.fullmatch(f"backups/(?:data|protected)/{ident}/[a-f0-9]{{32}}\\.pgdump\\.enc", record["object_key"]):
        raise ValueError("Invalid object key")
    target = os.environ[target_env]
    with tempfile.TemporaryDirectory() as work:
        path = Path(work, "restore.dump")
        checksum = hashlib.sha256()
        size = 0
        cipher = Cipher(algorithms.AES(encryption_key()),
                        modes.GCM(bytes.fromhex(record["nonce"]), bytes.fromhex(record["tag"]))).decryptor()
        cipher.authenticate_additional_data(aad(cfg, ident))
        response = s3.get_object(Bucket=cfg["bucket"], Key=record["object_key"])
        with response["Body"] as stream, path.open("wb") as output:
            for block in iter(lambda: stream.read(BLOCK), b""):
                checksum.update(block)
                size += len(block)
                output.write(cipher.update(block))
            output.write(cipher.finalize())
        if size != record["size"] or not hmac.compare_digest(checksum.hexdigest(), record["sha256"]):
            raise ValueError("Invalid backup checksum")
        env = database_env(target)
        # --dbname enables direct database restore. Never use --clean.
        dbname = env.get("PGDATABASE")
        if not dbname:
            raise ValueError("An explicit restore database name is required")
        with psycopg.connect(target, autocommit=True) as db:
            db.execute("SELECT pg_advisory_lock(58291343)")
            with db.transaction():
                if db.execute("""
                    SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                      WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname NOT IN ('information_schema','viapol_restore_state')
                        AND c.relkind IN ('r','p','v','m','S','f'))
                """).fetchone()[0]:
                    raise ValueError("Restore target must be an empty database")
                db.execute("""
                    CREATE SCHEMA IF NOT EXISTS viapol_restore_state;
                    CREATE TABLE IF NOT EXISTS viapol_restore_state.review (
                        id boolean PRIMARY KEY DEFAULT true CHECK (id),
                        archive text NOT NULL,
                        snapshot_at timestamptz NOT NULL,
                        planned boolean NOT NULL,
                        dump_restored boolean NOT NULL DEFAULT false,
                        prepared_at timestamptz,
                        released_at timestamptz
                    )
                """)
                db.execute("""
                    INSERT INTO viapol_restore_state.review(archive,snapshot_at,planned) VALUES(%s,%s,%s)
                    ON CONFLICT(id) DO UPDATE SET archive=excluded.archive,snapshot_at=excluded.snapshot_at,
                        planned=excluded.planned,dump_restored=false,prepared_at=NULL,released_at=NULL
                """, (ident, record.get("snapshot_at", record["created_at"]), planned))
            subprocess.run(["pg_restore", "--dbname", dbname, "--single-transaction", "--exit-on-error",
                            "--no-acl", "--no-owner", "--no-password", str(path)],
                           env=env, stderr=subprocess.DEVNULL, check=True)
            db.execute("UPDATE viapol_restore_state.review SET dump_restored=true WHERE id")
    return ident


def prune(s3, cfg):
    deadline = datetime.now(UTC) - timedelta(days=cfg["retention_days"])
    count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=cfg["bucket"], Prefix="backups/ready/"):
        for entry in page.get("Contents", []):
            if entry["LastModified"] >= deadline:
                continue
            ident = entry["Key"].removeprefix("backups/ready/").removesuffix(".json")
            if not re.fullmatch("[a-f0-9]{64}", ident):
                continue
            record = read_manifest(s3, cfg["bucket"], ident)
            if not record or record["installation"] != cfg["installation"] or record["owner"] != OWNER:
                continue
            if record["object_key"].startswith(f"backups/protected/{ident}/"):
                continue
            if not re.fullmatch(f"backups/data/{ident}/[a-f0-9]{{32}}\\.pgdump\\.enc", record["object_key"]):
                raise ValueError("Invalid deletion target")
            s3.delete_object(Bucket=cfg["bucket"], Key=entry["Key"])
            s3.delete_object(Bucket=cfg["bucket"], Key=record["object_key"])
            count += 1
    return count


def main():
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("create").add_argument("--operation", required=True)
    recovery = actions.add_parser("restore")
    recovery.add_argument("--archive-id", required=True)
    recovery.add_argument("--target-env", required=True)
    recovery.add_argument("--planned", action="store_true")
    actions.add_parser("prune")
    args = parser.parse_args()
    try:
        cfg = load()
        client = s3_client(cfg)
        if args.action == "create":
            result = create(client, cfg, args.operation)
        elif args.action == "restore":
            result = {"restored": restore(client, cfg, args.archive_id, args.target_env, planned=args.planned),
                      "requires_review": True}
        else:
            result = {"removed": prune(client, cfg)}
        print(json.dumps(result))
    except Exception as exc:  # noqa: BLE001 - never expose storage or database credentials in CLI errors
        print(f"Backup operation failed ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

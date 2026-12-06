#!/bin/sh
set -eu
umask 077
work=$(mktemp -d)
export MC_CONFIG_DIR="$work/mc"
trap 'rm -rf "$work"' EXIT
[ "$VIAPOL_BACKUP_ACCESS_KEY" != "$AIRFLOW_BACKUP_ACCESS_KEY" ]
[ "$VIAPOL_BACKUP_ACCESS_KEY" != "$MINIO_ROOT_USER" ]
[ "$AIRFLOW_BACKUP_ACCESS_KEY" != "$MINIO_ROOT_USER" ]
[ "$VIAPOL_BACKUP_BUCKET" != "$AIRFLOW_BACKUP_BUCKET" ]
deadline=$(( $(date +%s) + ${VIAPOL_MINIO_READY_TIMEOUT_SECONDS:-90} ))
until mc alias set local http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null 2>&1; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "MinIO readiness check timed out" >&2
        exit 1
    fi
    sleep 1
done
provision() {
    role=$1 bucket=$2 user=$3 password=$4
    case "$bucket" in ""|*[!a-z0-9.-]*) echo "Invalid bucket" >&2; exit 1;; esac
    mc mb --ignore-existing "local/$bucket" >/dev/null
    mc anonymous set none "local/$bucket" >/dev/null
    cat > "$work/$role.json" <<POLICY
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["s3:GetBucketLocation","s3:ListBucket","s3:ListBucketMultipartUploads"],"Resource":["arn:aws:s3:::$bucket"]},
 {"Effect":"Allow","Action":["s3:GetObject","s3:PutObject","s3:DeleteObject","s3:AbortMultipartUpload","s3:ListMultipartUploadParts"],"Resource":["arn:aws:s3:::$bucket/backups/*"]}
]}
POLICY
    mc admin policy create local "$role" "$work/$role.json" >/dev/null
    mc admin user add local "$user" "$password" >/dev/null
    mc admin policy attach local "$role" --user "$user" >/dev/null
}
provision viapol-application-backup "$VIAPOL_BACKUP_BUCKET" "$VIAPOL_BACKUP_ACCESS_KEY" "$VIAPOL_BACKUP_SECRET_KEY"
provision viapol-metadata-backup "$AIRFLOW_BACKUP_BUCKET" "$AIRFLOW_BACKUP_ACCESS_KEY" "$AIRFLOW_BACKUP_SECRET_KEY"
echo "Private backup storage ready"

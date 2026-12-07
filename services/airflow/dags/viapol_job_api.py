"""Call the Viapol service API and recover results after a lost response."""

import json
import os
import time
import urllib.request
from http.client import HTTPException
from urllib.error import HTTPError


def request(path, *, method="GET", key=None, timeout=300):
    headers = {"Authorization": "Bearer " + os.environ["VIAPOL_AIRFLOW_SERVICE_TOKEN"]}
    if key is not None:
        headers["Idempotency-Key"] = key
    url = os.environ["VIAPOL_API_URL"].rstrip("/") + path
    req = urllib.request.Request(url, headers=headers, data=b"" if method == "POST" else None, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.status, json.load(response)


def _outcome_unknown(error):
    return not isinstance(error, HTTPError) or error.code == 408 or 500 <= error.code < 600


def _receipt(path, key, timeout):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            status, result = request(path, key=key, timeout=remaining)
        except (OSError, HTTPException, ValueError) as error:
            if isinstance(error, HTTPError) and error.code == 404:
                return None
            if not _outcome_unknown(error):
                raise
        else:
            if status != 202:
                return result
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise TimeoutError("Timed out waiting for the Viapol job receipt")


def run_job(job, run_id, *, timeout=300):
    path = "/internal/jobs/" + job
    key = f"airflow:{job}/{run_id}"
    scheduled = str(not run_id.startswith("manual")).lower()
    for attempt in range(2):
        try:
            _, result = request(f"{path}?scheduled={scheduled}", method="POST", key=key, timeout=timeout)
            return result
        except (OSError, HTTPException, ValueError) as error:
            if not _outcome_unknown(error):
                raise
            if (result := _receipt(path, key, timeout)) is not None:
                return result
            # A missing receipt permits one re-send with the original run ID.
            if attempt:
                raise

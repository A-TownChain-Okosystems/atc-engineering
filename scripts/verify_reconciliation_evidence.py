"""Verify external GitHub Actions evidence before accepting VERIFIED claims.

This module is intentionally separate from the status-shape validator. It queries
GitHub's API for the run, job, step, job logs, and (when claimed) artifact bytes.
Missing, inaccessible, mismatched, or unsuccessful evidence fails closed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any

SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
API = "https://api.github.com"
PAGE_SIZE = 100
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_SECONDS = 0.25
MAX_BACKOFF_SECONDS = 2.0


class EvidenceVerificationError(ValueError):
    """External evidence cannot be independently verified."""


class GitHubActionsEvidenceVerifier:
    def __init__(
        self,
        repository: str,
        token: str,
        opener=None,
        sleep=None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
    ) -> None:
        if not re.fullmatch(r"[^/\s]+/[^/\s]+", repository):
            raise EvidenceVerificationError("repository must be owner/name")
        if not token:
            raise EvidenceVerificationError("GITHUB_TOKEN is required")
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
            raise EvidenceVerificationError("max_attempts must be a positive integer")
        if not isinstance(backoff_seconds, (int, float)) or backoff_seconds < 0:
            raise EvidenceVerificationError("backoff_seconds must be non-negative")
        self.repository = repository
        self.token = token
        self.opener = opener or urllib.request.urlopen
        self.sleep = sleep or time.sleep
        self.max_attempts = max_attempts
        self.backoff_seconds = float(backoff_seconds)

    @staticmethod
    def _error_body(body: bytes) -> str:
        return body[:512].decode("utf-8", errors="replace").strip()

    def _retry_delay(self, attempt: int) -> float:
        return min(self.backoff_seconds * (2**attempt), MAX_BACKOFF_SECONDS)

    def _get(self, path: str, *, accept: str = "application/vnd.github+json") -> bytes:
        request = urllib.request.Request(
            f"{API}/repos/{self.repository}/{path.lstrip('/')}",
            headers={
                "Accept": accept,
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "atc-reconciliation-evidence-verifier",
            },
        )
        last_error = "unknown transport error"

        for attempt in range(self.max_attempts):
            try:
                with self.opener(request, timeout=30) as response:
                    status = getattr(response, "status", None)
                    if status is None and callable(getattr(response, "getcode", None)):
                        status = response.getcode()
                    body = response.read()

                if status is not None and not 200 <= status < 300:
                    detail = self._error_body(body)
                    last_error = f"HTTP {status} for {path}" + (f": {detail}" if detail else "")
                    retryable = status == 429 or 500 <= status <= 599
                    if retryable and attempt + 1 < self.max_attempts:
                        self.sleep(self._retry_delay(attempt))
                        continue
                    raise EvidenceVerificationError(
                        f"{last_error}; attempts={attempt + 1}"
                    )

                if not body:
                    raise EvidenceVerificationError(
                        f"empty response for required evidence endpoint: {path}"
                    )
                return body

            except urllib.error.HTTPError as exc:
                try:
                    error_body = exc.read()
                except OSError:
                    error_body = b""
                detail = self._error_body(error_body)
                last_error = f"HTTP {exc.code} for {path}" + (f": {detail}" if detail else "")
                retryable = exc.code == 429 or 500 <= exc.code <= 599
                if retryable and attempt + 1 < self.max_attempts:
                    self.sleep(self._retry_delay(attempt))
                    continue
                raise EvidenceVerificationError(
                    f"{last_error}; attempts={attempt + 1}"
                ) from exc

            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = f"transport error for {path}: {exc}"
                if attempt + 1 < self.max_attempts:
                    self.sleep(self._retry_delay(attempt))
                    continue
                raise EvidenceVerificationError(
                    f"{last_error}; attempts={attempt + 1}"
                ) from exc

        raise EvidenceVerificationError(
            f"{last_error}; retry limit exhausted after {self.max_attempts} attempts"
        )

    def _json(self, path: str) -> dict[str, Any]:
        try:
            value = json.loads(self._get(path))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise EvidenceVerificationError(
                f"invalid JSON from evidence endpoint: {path}"
            ) from exc
        if not isinstance(value, dict):
            raise EvidenceVerificationError(
                f"unexpected JSON shape from evidence endpoint: {path}"
            )
        return value

    def _list_pages(self, path: str, list_key: str) -> list[dict[str, Any]]:
        """Read every page and prove the returned count equals total_count.

        Empty results are returned only when the API explicitly reports
        total_count=0 and an empty array. Callers still decide whether zero
        results satisfy the evidence contract (required jobs/artifacts do not).
        """
        page = 1
        expected_total: int | None = None
        collected: list[dict[str, Any]] = []
        seen_ids: set[int | str] = set()

        while True:
            separator = "&" if "?" in path else "?"
            payload = self._json(
                f"{path}{separator}per_page={PAGE_SIZE}&page={page}"
            )
            values = payload.get(list_key)
            total = payload.get("total_count")

            if not isinstance(values, list):
                raise EvidenceVerificationError(
                    f"{list_key} list is missing or malformed on page {page}"
                )
            if not isinstance(total, int) or isinstance(total, bool) or total < 0:
                raise EvidenceVerificationError(
                    f"{list_key} total_count is missing or invalid on page {page}"
                )
            if expected_total is None:
                expected_total = total
            elif total != expected_total:
                raise EvidenceVerificationError(
                    f"{list_key} total_count changed between pages "
                    f"({expected_total} -> {total})"
                )

            if len(values) > PAGE_SIZE:
                raise EvidenceVerificationError(
                    f"{list_key} page {page} exceeds page size {PAGE_SIZE}"
                )
            if expected_total == 0:
                if values:
                    raise EvidenceVerificationError(
                        f"{list_key} returned items while total_count is zero"
                    )
                return []
            if not values:
                raise EvidenceVerificationError(
                    f"{list_key} page {page} is empty before total_count was reached"
                )

            for item in values:
                if not isinstance(item, dict):
                    raise EvidenceVerificationError(
                        f"{list_key} page {page} contains a malformed item"
                    )
                item_id = item.get("id")
                if item_id is not None:
                    if not isinstance(item_id, (int, str)) or isinstance(item_id, bool):
                        raise EvidenceVerificationError(
                            f"{list_key} page {page} contains an invalid item ID"
                        )
                    if item_id in seen_ids:
                        raise EvidenceVerificationError(
                            f"{list_key} contains duplicate item ID {item_id}"
                        )
                    seen_ids.add(item_id)
                collected.append(item)

            if len(collected) > expected_total:
                raise EvidenceVerificationError(
                    f"{list_key} returned more items than total_count"
                )
            if len(collected) == expected_total:
                return collected
            if len(values) < PAGE_SIZE:
                raise EvidenceVerificationError(
                    f"{list_key} pagination incomplete: "
                    f"received {len(collected)} of {expected_total} items"
                )
            page += 1

    def verify_item(self, item: dict[str, Any], checked_sha: str) -> dict[str, Any]:
        if not isinstance(item, dict):
            raise EvidenceVerificationError("each evidence item must be an object")
        run_id = item.get("workflow_run_id")
        job_name = item.get("job")
        step_name = item.get("step")
        evidence_sha = item.get("head_sha")
        if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
            raise EvidenceVerificationError("workflow_run_id must be a positive integer")
        if not isinstance(checked_sha, str) or not SHA40.fullmatch(checked_sha):
            raise EvidenceVerificationError("checked_commit_sha must be a full lowercase SHA")
        if evidence_sha != checked_sha or not isinstance(evidence_sha, str) or not SHA40.fullmatch(evidence_sha):
            raise EvidenceVerificationError("evidence head SHA does not match checked commit SHA")
        if not isinstance(job_name, str) or not job_name.strip():
            raise EvidenceVerificationError("job identity is required")
        if not isinstance(step_name, str) or not step_name.strip():
            raise EvidenceVerificationError("step identity is required")

        run = self._json(f"actions/runs/{run_id}")
        if run.get("id") != run_id:
            raise EvidenceVerificationError("workflow run ID mismatch")
        if run.get("head_sha") != checked_sha:
            raise EvidenceVerificationError("workflow run head SHA mismatch")
        expected_branch = item.get("head_branch")
        if expected_branch is not None:
            if not isinstance(expected_branch, str) or not expected_branch.strip():
                raise EvidenceVerificationError("head_branch must be a non-empty string when supplied")
            if run.get("head_branch") != expected_branch:
                raise EvidenceVerificationError("workflow run branch mismatch")
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            raise EvidenceVerificationError("workflow run is not completed successfully")

        jobs = self._list_pages(f"actions/runs/{run_id}/jobs", "jobs")
        matches = [job for job in jobs if job.get("name") == job_name]
        if len(matches) != 1:
            raise EvidenceVerificationError("named job is missing or ambiguous")
        job = matches[0]
        if job.get("head_sha") not in (None, checked_sha):
            raise EvidenceVerificationError("job head SHA mismatch")
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            raise EvidenceVerificationError("named job did not complete successfully")
        job_id = job.get("id")
        if not isinstance(job_id, int) or isinstance(job_id, bool) or job_id <= 0:
            raise EvidenceVerificationError("named job has no valid job ID")
        steps = job.get("steps")
        if not isinstance(steps, list):
            raise EvidenceVerificationError("job step list is missing")
        if any(not isinstance(step, dict) for step in steps):
            raise EvidenceVerificationError("job step list contains a malformed item")
        step_matches = [step for step in steps if step.get("name") == step_name]
        if len(step_matches) != 1:
            raise EvidenceVerificationError("named step is missing or ambiguous")
        step = step_matches[0]
        if step.get("status") != "completed" or step.get("conclusion") != "success":
            raise EvidenceVerificationError("named step did not complete successfully")

        logs = self._get(f"actions/jobs/{job_id}/logs", accept="application/vnd.github+json")
        if not logs.strip():
            raise EvidenceVerificationError("job logs are empty")
        log_sha256 = hashlib.sha256(logs).hexdigest()
        expected_log_hash = item.get("log_sha256")
        if not isinstance(expected_log_hash, str) or not SHA256.fullmatch(expected_log_hash):
            raise EvidenceVerificationError("log_sha256 must be supplied as a full lowercase SHA-256")
        if log_sha256 != expected_log_hash:
            raise EvidenceVerificationError("job log SHA-256 mismatch")

        artifact_verified = False
        artifact_id = item.get("artifact_id")
        artifact_sha256 = item.get("artifact_sha256")
        if artifact_id is not None or artifact_sha256 is not None:
            if not isinstance(artifact_id, int) or isinstance(artifact_id, bool) or artifact_id <= 0:
                raise EvidenceVerificationError("artifact_id must be a positive integer")
            if not isinstance(artifact_sha256, str) or not SHA256.fullmatch(artifact_sha256):
                raise EvidenceVerificationError("artifact_sha256 must be a full lowercase SHA-256")
            artifacts = self._list_pages(
                f"actions/runs/{run_id}/artifacts", "artifacts"
            )
            found = [artifact for artifact in artifacts if artifact.get("id") == artifact_id]
            if len(found) != 1:
                raise EvidenceVerificationError("artifact is missing or ambiguous for the referenced run")
            artifact = found[0]
            workflow_run = artifact.get("workflow_run")
            if (
                artifact.get("expired") is not False
                or not isinstance(workflow_run, dict)
                or workflow_run.get("id") != run_id
            ):
                raise EvidenceVerificationError("artifact is expired, malformed, or belongs to another workflow run")
            archive = self._get(
                f"actions/artifacts/{artifact_id}/zip",
                accept="application/vnd.github+json",
            )
            actual_hash = hashlib.sha256(archive).hexdigest()
            if actual_hash != artifact_sha256:
                raise EvidenceVerificationError("artifact ZIP SHA-256 mismatch")
            artifact_verified = True

        return {
            "workflow_run_id": run_id,
            "run_conclusion": run["conclusion"],
            "job_id": job_id,
            "job": job_name,
            "step": step_name,
            "step_conclusion": step["conclusion"],
            "job_log_sha256": log_sha256,
            "artifact_verified": artifact_verified,
            "result": "VERIFIED",
        }

    def verify_claim(self, claim: dict[str, Any]) -> list[dict[str, Any]]:
        if not isinstance(claim, dict) or claim.get("status") != "VERIFIED" or claim.get("decision") != "PASS":
            raise EvidenceVerificationError("only explicit VERIFIED/PASS claims can be externally verified")
        checked_sha = claim.get("checked_commit_sha")
        evidence = claim.get("evidence")
        if not isinstance(checked_sha, str) or not SHA40.fullmatch(checked_sha):
            raise EvidenceVerificationError("checked_commit_sha must be a full lowercase SHA")
        if not isinstance(evidence, list) or not evidence:
            raise EvidenceVerificationError("claim must contain non-empty evidence")
        return [self.verify_item(item, checked_sha) for item in evidence]


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if len(argv) != 2:
        print("usage: python scripts/verify_reconciliation_evidence.py OWNER/REPO CLAIM.json", file=sys.stderr)
        return 2
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        print("BLOCKED: GITHUB_TOKEN is required", file=sys.stderr)
        return 2
    try:
        with open(argv[1], encoding="utf-8") as source:
            claim = json.load(source)
        verifier = GitHubActionsEvidenceVerifier(argv[0], token)
        result = verifier.verify_claim(claim)
    except (OSError, json.JSONDecodeError, EvidenceVerificationError) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "VERIFIED", "evidence": result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

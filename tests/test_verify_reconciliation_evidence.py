import hashlib
import io
import json
import urllib.error
import unittest
from urllib.parse import urlsplit

from scripts.verify_reconciliation_evidence import (
    EvidenceVerificationError,
    GitHubActionsEvidenceVerifier,
)

SHA = "a" * 40
LOGS = b"Step: verify-status-contract\nexit code: 0\n"
ARCHIVE = b"fake-but-deterministic-zip-bytes"
RUN_PATH = "/actions/runs/123"
JOBS_PAGE_1 = "/actions/runs/123/jobs?per_page=100&page=1"
ARTIFACTS_PAGE_1 = "/actions/runs/123/artifacts?per_page=100&page=1"


class Response:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def fixture_responses():
    return {
        RUN_PATH: {
            "id": 123,
            "head_sha": SHA,
            "head_branch": "main",
            "status": "completed",
            "conclusion": "success",
        },
        JOBS_PAGE_1: {
            "total_count": 1,
            "jobs": [{
                "id": 456,
                "name": "contract-tests",
                "head_sha": SHA,
                "status": "completed",
                "conclusion": "success",
                "steps": [{
                    "name": "verify-status-contract",
                    "status": "completed",
                    "conclusion": "success",
                }],
            }],
        },
        "/actions/jobs/456/logs": LOGS,
        ARTIFACTS_PAGE_1: {
            "total_count": 1,
            "artifacts": [{
                "id": 789,
                "expired": False,
                "workflow_run": {"id": 123},
            }],
        },
        "/actions/artifacts/789/zip": ARCHIVE,
    }


def valid_claim():
    return {
        "status": "VERIFIED",
        "decision": "PASS",
        "checked_commit_sha": SHA,
        "evidence": [{
            "evidence_id": "e1",
            "head_sha": SHA,
            "head_branch": "main",
            "workflow_run_id": 123,
            "job": "contract-tests",
            "step": "verify-status-contract",
            "log_sha256": hashlib.sha256(LOGS).hexdigest(),
            "artifact_id": 789,
            "artifact_sha256": hashlib.sha256(ARCHIVE).hexdigest(),
        }],
    }


def make_opener(responses):
    def open_request(request, timeout=30):
        parsed = urlsplit(request.full_url)
        path = parsed.path.split("/repos/owner/repo/", 1)[1]
        key = "/" + path
        if parsed.query:
            key += "?" + parsed.query
        if key not in responses:
            raise AssertionError(f"unexpected API request: {key}")
        value = responses[key]
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        return Response(body)
    return open_request


def verifier(responses=None, opener=None, **kwargs):
    responses = responses if responses is not None else fixture_responses()
    return GitHubActionsEvidenceVerifier(
        "owner/repo",
        "test-token",
        opener=opener or make_opener(responses),
        sleep=lambda _delay: None,
        **kwargs,
    )


def http_error(request, status, body=b"simulated API error"):
    return urllib.error.HTTPError(
        request.full_url,
        status,
        "simulated",
        hdrs=None,
        fp=io.BytesIO(body),
    )


class VerifyExternalEvidenceTests(unittest.TestCase):
    def test_success_requires_real_run_job_step_logs_and_artifact_hash(self):
        result = verifier().verify_claim(valid_claim())
        self.assertEqual(result[0]["result"], "VERIFIED")
        self.assertEqual(result[0]["job_log_sha256"], hashlib.sha256(LOGS).hexdigest())
        self.assertTrue(result[0]["artifact_verified"])

    def test_wrong_run_sha_blocks(self):
        responses = fixture_responses()
        responses[RUN_PATH]["head_sha"] = "c" * 40
        with self.assertRaisesRegex(EvidenceVerificationError, "run head SHA mismatch"):
            verifier(responses).verify_claim(valid_claim())

    def test_wrong_branch_blocks(self):
        responses = fixture_responses()
        responses[RUN_PATH]["head_branch"] = "feature/other"
        with self.assertRaisesRegex(EvidenceVerificationError, "branch mismatch"):
            verifier(responses).verify_claim(valid_claim())

    def test_empty_object_run_payload_blocks(self):
        responses = fixture_responses()
        responses[RUN_PATH] = {}
        with self.assertRaisesRegex(EvidenceVerificationError, "run ID mismatch"):
            verifier(responses).verify_claim(valid_claim())

    def test_missing_total_count_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1] = {"jobs": responses[JOBS_PAGE_1]["jobs"]}
        with self.assertRaisesRegex(EvidenceVerificationError, "total_count is missing or invalid"):
            verifier(responses).verify_claim(valid_claim())

    def test_malformed_job_item_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1] = {"total_count": 1, "jobs": [None]}
        with self.assertRaisesRegex(EvidenceVerificationError, "malformed item"):
            verifier(responses).verify_claim(valid_claim())

    def test_failed_job_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1]["jobs"][0]["conclusion"] = "failure"
        with self.assertRaisesRegex(EvidenceVerificationError, "job did not complete successfully"):
            verifier(responses).verify_claim(valid_claim())

    def test_queued_run_blocks(self):
        responses = fixture_responses()
        responses[RUN_PATH]["status"] = "in_progress"
        responses[RUN_PATH]["conclusion"] = None
        with self.assertRaisesRegex(EvidenceVerificationError, "not completed successfully"):
            verifier(responses).verify_claim(valid_claim())

    def test_missing_log_hash_blocks(self):
        claim = valid_claim()
        del claim["evidence"][0]["log_sha256"]
        with self.assertRaisesRegex(EvidenceVerificationError, "log_sha256 must be supplied"):
            verifier().verify_claim(claim)

    def test_missing_step_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1]["jobs"][0]["steps"] = []
        with self.assertRaisesRegex(EvidenceVerificationError, "step is missing"):
            verifier(responses).verify_claim(valid_claim())

    def test_malformed_step_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1]["jobs"][0]["steps"] = [None]
        with self.assertRaisesRegex(EvidenceVerificationError, "malformed item"):
            verifier(responses).verify_claim(valid_claim())

    def test_failed_step_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1]["jobs"][0]["steps"][0]["conclusion"] = "failure"
        with self.assertRaisesRegex(EvidenceVerificationError, "step did not complete successfully"):
            verifier(responses).verify_claim(valid_claim())

    def test_missing_logs_blocks(self):
        responses = fixture_responses()
        responses["/actions/jobs/456/logs"] = b""
        with self.assertRaisesRegex(EvidenceVerificationError, "empty response"):
            verifier(responses).verify_claim(valid_claim())

    def test_missing_artifact_blocks(self):
        responses = fixture_responses()
        responses[ARTIFACTS_PAGE_1] = {"total_count": 0, "artifacts": []}
        with self.assertRaisesRegex(EvidenceVerificationError, "artifact is missing"):
            verifier(responses).verify_claim(valid_claim())

    def test_artifact_hash_mismatch_blocks(self):
        claim = valid_claim()
        claim["evidence"][0]["artifact_sha256"] = "0" * 64
        with self.assertRaisesRegex(EvidenceVerificationError, "artifact ZIP SHA-256 mismatch"):
            verifier().verify_claim(claim)

    def test_expired_artifact_blocks(self):
        responses = fixture_responses()
        responses[ARTIFACTS_PAGE_1]["artifacts"][0]["expired"] = True
        with self.assertRaisesRegex(EvidenceVerificationError, "expired"):
            verifier(responses).verify_claim(valid_claim())

    def test_mismatched_evidence_sha_blocks_before_api_access(self):
        claim = valid_claim()
        claim["evidence"][0]["head_sha"] = "c" * 40
        with self.assertRaisesRegex(EvidenceVerificationError, "does not match checked commit"):
            verifier().verify_claim(claim)

    def test_empty_response_blocks(self):
        responses = fixture_responses()
        responses[RUN_PATH] = b""
        with self.assertRaisesRegex(EvidenceVerificationError, "empty response"):
            verifier(responses).verify_claim(valid_claim())

    def test_malformed_json_blocks(self):
        responses = fixture_responses()
        responses[RUN_PATH] = b"{not-json"
        with self.assertRaisesRegex(EvidenceVerificationError, "invalid JSON"):
            verifier(responses).verify_claim(valid_claim())

    def test_wrong_json_shape_blocks(self):
        responses = fixture_responses()
        responses[RUN_PATH] = b"[]"
        with self.assertRaisesRegex(EvidenceVerificationError, "unexpected JSON shape"):
            verifier(responses).verify_claim(valid_claim())

    def test_legitimate_zero_jobs_is_not_a_clean_pass(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1] = {"total_count": 0, "jobs": []}
        with self.assertRaisesRegex(EvidenceVerificationError, "job is missing or ambiguous"):
            verifier(responses).verify_claim(valid_claim())

    def test_incomplete_jobs_page_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1] = {"total_count": 2, "jobs": [responses[JOBS_PAGE_1]["jobs"][0]]}
        with self.assertRaisesRegex(EvidenceVerificationError, "pagination incomplete"):
            verifier(responses).verify_claim(valid_claim())

    def test_incomplete_artifacts_page_blocks(self):
        responses = fixture_responses()
        responses[ARTIFACTS_PAGE_1] = {
            "total_count": 2,
            "artifacts": [responses[ARTIFACTS_PAGE_1]["artifacts"][0]],
        }
        with self.assertRaisesRegex(EvidenceVerificationError, "pagination incomplete"):
            verifier(responses).verify_claim(valid_claim())

    def test_multiple_job_pages_are_collected(self):
        responses = fixture_responses()
        dummy = [
            {"id": 1000 + index, "name": f"other-{index}"}
            for index in range(100)
        ]
        responses[JOBS_PAGE_1] = {"total_count": 101, "jobs": dummy}
        responses["/actions/runs/123/jobs?per_page=100&page=2"] = {
            "total_count": 101,
            "jobs": [{
                "id": 456,
                "name": "contract-tests",
                "head_sha": SHA,
                "status": "completed",
                "conclusion": "success",
                "steps": [{
                    "name": "verify-status-contract",
                    "status": "completed",
                    "conclusion": "success",
                }],
            }],
        }
        result = verifier(responses).verify_claim(valid_claim())
        self.assertEqual(result[0]["result"], "VERIFIED")

    def test_multiple_artifact_pages_are_collected(self):
        responses = fixture_responses()
        dummy = [
            {"id": 2000 + index, "expired": False, "workflow_run": {"id": 123}}
            for index in range(100)
        ]
        responses[ARTIFACTS_PAGE_1] = {"total_count": 101, "artifacts": dummy}
        responses["/actions/runs/123/artifacts?per_page=100&page=2"] = {
            "total_count": 101,
            "artifacts": [{
                "id": 789,
                "expired": False,
                "workflow_run": {"id": 123},
            }],
        }
        result = verifier(responses).verify_claim(valid_claim())
        self.assertTrue(result[0]["artifact_verified"])

    def test_missing_second_page_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1] = {
            "total_count": 101,
            "jobs": [{"id": 1000 + index, "name": f"other-{index}"} for index in range(100)],
        }
        responses["/actions/runs/123/jobs?per_page=100&page=2"] = {
            "total_count": 101,
            "jobs": [],
        }
        with self.assertRaisesRegex(EvidenceVerificationError, "page 2 is empty"):
            verifier(responses).verify_claim(valid_claim())

    def test_total_count_change_between_pages_blocks(self):
        responses = fixture_responses()
        responses[JOBS_PAGE_1] = {
            "total_count": 101,
            "jobs": [{"id": 1000 + index, "name": f"other-{index}"} for index in range(100)],
        }
        responses["/actions/runs/123/jobs?per_page=100&page=2"] = {
            "total_count": 102,
            "jobs": [{"id": 456, "name": "contract-tests"}],
        }
        with self.assertRaisesRegex(EvidenceVerificationError, "total_count changed"):
            verifier(responses).verify_claim(valid_claim())

    def test_duplicate_items_across_pages_block(self):
        responses = fixture_responses()
        first_page = [{"id": 1000 + index, "name": f"other-{index}"} for index in range(100)]
        responses[JOBS_PAGE_1] = {"total_count": 101, "jobs": first_page}
        responses["/actions/runs/123/jobs?per_page=100&page=2"] = {
            "total_count": 101,
            "jobs": [{"id": 1000, "name": "duplicate"}],
        }
        with self.assertRaisesRegex(EvidenceVerificationError, "duplicate item ID"):
            verifier(responses).verify_claim(valid_claim())

    def test_429_retries_then_recovers(self):
        responses = fixture_responses()
        fallback = make_opener(responses)
        calls = []

        def opener(request, timeout=30):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise http_error(request, 429, b"rate limit")
            return fallback(request, timeout)

        result = verifier(opener=opener).verify_claim(valid_claim())
        self.assertEqual(result[0]["result"], "VERIFIED")
        self.assertEqual(len(calls), 6)

    def test_503_retry_exhaustion_blocks(self):
        calls = []

        def opener(request, timeout=30):
            calls.append(request.full_url)
            raise http_error(request, 503, b"server unavailable")

        subject = verifier(opener=opener, max_attempts=3)
        with self.assertRaisesRegex(EvidenceVerificationError, "HTTP 503.*attempts=3"):
            subject.verify_claim(valid_claim())
        self.assertEqual(len(calls), 3)

    def test_403_is_not_retried(self):
        calls = []

        def opener(request, timeout=30):
            calls.append(request.full_url)
            raise http_error(request, 403, b"forbidden")

        with self.assertRaisesRegex(EvidenceVerificationError, "HTTP 403.*attempts=1"):
            verifier(opener=opener).verify_claim(valid_claim())
        self.assertEqual(len(calls), 1)

    def test_401_and_404_are_not_retried(self):
        for status in (401, 404):
            with self.subTest(status=status):
                calls = []

                def opener(request, timeout=30):
                    calls.append(request.full_url)
                    raise http_error(request, status, b"permanent API error")

                with self.assertRaisesRegex(EvidenceVerificationError, f"HTTP {status}.*attempts=1"):
                    verifier(opener=opener).verify_claim(valid_claim())
                self.assertEqual(len(calls), 1)

    def test_transient_transport_error_retries_then_recovers(self):
        fallback = make_opener(fixture_responses())
        calls = []

        def opener(request, timeout=30):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise urllib.error.URLError("temporary network failure")
            return fallback(request, timeout)

        result = verifier(opener=opener).verify_claim(valid_claim())
        self.assertEqual(result[0]["result"], "VERIFIED")
        self.assertEqual(len(calls), 6)

    def test_unavailable_endpoint_blocks_after_bounded_retries(self):
        calls = []

        def unavailable(request, timeout=30):
            calls.append(request.full_url)
            raise OSError("simulated unavailable endpoint")

        subject = verifier(opener=unavailable, max_attempts=3)
        with self.assertRaisesRegex(EvidenceVerificationError, "attempts=3"):
            subject.verify_claim(valid_claim())
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()

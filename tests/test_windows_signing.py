import hashlib
import json
import re
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import sign_windows  # noqa: E402
from build_provenance import record, verify  # noqa: E402


def make_pe(marker):
    data = bytearray(128)
    data[:2] = b"MZ"
    data[60:64] = (64).to_bytes(4, "little")
    data[64:68] = b"PE\0\0"
    data[68:70] = (0x8664).to_bytes(2, "little")
    data[88:90] = (0x20B).to_bytes(2, "little")
    data[90:90 + len(marker)] = marker
    return bytes(data)


def make_evidence(publisher, original, signed, path="datetime.exe"):
    return {
        "schema_version": 1,
        "source": {
            "repository": sign_windows.REPOSITORY,
            "repository_id": sign_windows.REPOSITORY_ID,
            "owner_id": sign_windows.OWNER_ID,
            "workflow_ref": sign_windows.CALLER_WORKFLOWS[1],
            "service_workflow_ref": sign_windows.CENTRAL_WORKFLOW,
            "ref": "refs/heads/main",
            "event": "workflow_dispatch",
            "commit": "a" * 40,
            "run_id": "12345",
            "run_attempt": "2",
            "artifact_id": "67890",
            "artifact_sha256": "sha256:" + "1" * 64,
            "policy_ref": sign_windows.CENTRAL_POLICY,
            "policy_sha": "b" * 40,
        },
        "files": [
            {
                "path": path,
                "original_sha256": hashlib.sha256(original).hexdigest(),
                "signed_sha256": hashlib.sha256(signed).hexdigest(),
                "signature": {
                    "valid": True,
                    "timestamped": True,
                    "subject": publisher,
                    "profile_eku": sign_windows.PROFILE_EKU,
                    "signer_root_sha256": sign_windows.SIGNER_ROOT_SHA256,
                    "timestamp_root_sha256": sign_windows.TIMESTAMP_ROOT_SHA256,
                },
            }
        ],
    }


def make_expected():
    return {
        "run_id": "12345",
        "run_attempt": "2",
        "head_sha": "a" * 40,
        "workflow_path": ".github/workflows/windows-signing.yml",
        "artifact_id": "98765",
        "artifact_digest": "sha256:" + "2" * 64,
        "unsigned_artifact_id": "67890",
        "unsigned_artifact_digest": "sha256:" + "1" * 64,
    }


class CentralSigningPinTests(unittest.TestCase):
    def test_workflows_pin_the_central_service_and_capture_upload_outputs(self):
        pin = sign_windows.CENTRAL_WORKFLOW
        for workflow, job in (
            (".github/workflows/windows-signing.yml", "sign"),
            (".github/workflows/publish.yml", "windows-sign"),
        ):
            contents = (REPO_ROOT / workflow).read_text(encoding="utf-8")
            with self.subTest(workflow=workflow):
                self.assertIn(f"uses: {pin}", contents)
                self.assertIn("id-token: write", contents)
                self.assertIn("compression-level: 0", contents)
                self.assertIn("windows-unsigned-${{ github.run_id }}-${{ github.run_attempt }}", contents)
        for workflow in (".github/workflows/windows-signing.yml", ".github/workflows/publish.yml"):
            contents = (REPO_ROOT / workflow).read_text(encoding="utf-8")
            self.assertIn("artifact-ids: ${{ needs.", contents, workflow)
            self.assertIn("merge-multiple: true", contents, workflow)

    def test_canary_is_guarded_to_the_exact_repository_and_main(self):
        contents = (REPO_ROOT / ".github/workflows/windows-signing.yml").read_text(encoding="utf-8")
        for fragment in (
            "github.repository == 'miyako/DateTime'",
            "github.repository_id == '1446691217'",
            "github.repository_owner_id == '1725068'",
            "github.ref == 'refs/heads/main'",
        ):
            self.assertIn(fragment, contents)

    def test_publish_stages_only_the_verified_signed_windows_cli(self):
        contents = (REPO_ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
        self.assertIn("name: cli-windows-x64-signed", contents)
        self.assertNotIn("name: cli-windows-x64-signed2", contents)
        jobs = {}
        sections = re.split(r"\n  (?=[a-z][a-z0-9-]*:\n)", contents.split("\njobs:\n", 1)[1])
        for section in sections:
            jobs[section.split(":", 1)[0].strip()] = section
        downloads = {name for name, body in jobs.items() if "name: cli-windows-x64\n" in body}
        self.assertEqual(downloads, {"windows-unsigned", "windows-signed"},
                         "only the signing staging jobs may download the unsigned Windows CLI")
        self.assertIn("name: cli-windows-x64-signed\n", jobs["compile"])
        for variable in ("SIGNED_ARTIFACT_ID", "SIGNED_ARTIFACT_DIGEST",
                         "UNSIGNED_ARTIFACT_ID", "UNSIGNED_ARTIFACT_DIGEST"):
            self.assertIn(f"      {variable}: ${{{{ needs.", jobs["windows-signed"],
                          "sign_windows.py stage reads the signing artifact bindings from env")

    def test_signing_helper_is_a_bound_build_input(self):
        contents = (REPO_ROOT / "scripts/build_provenance.py").read_text(encoding="utf-8")
        self.assertIn('"scripts/sign_windows.py"', contents)
        self.assertIn('".github/workflows/windows-signing.yml"', contents)


class VerifySignedWindowsArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "artifact"
        (self.root / "original").mkdir(parents=True)
        (self.root / "signed").mkdir()
        self.original = make_pe(b"unsigned")
        self.signed = make_pe(b"signed")
        (self.root / "original/datetime.exe").write_bytes(self.original)
        (self.root / "signed/datetime.exe").write_bytes(self.signed)
        self.evidence = make_evidence(sign_windows.PUBLISHER_SUBJECT, self.original, self.signed)
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        self.expected = make_expected()

    def tearDown(self):
        self.temp.cleanup()

    def test_accepts_exact_central_evidence_and_file_layout(self):
        result = sign_windows._verify_artifact_files(self.root, self.expected)
        self.assertEqual(result["files"][0]["signed_sha256"],
                         hashlib.sha256(self.signed).hexdigest())

    def test_accepts_the_publish_caller_workflow_ref(self):
        self.evidence["source"]["workflow_ref"] = sign_windows.CALLER_WORKFLOWS[0]
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_unexpected_artifact_files(self):
        (self.root / "unexpected.txt").write_text("unexpected", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unexpected file layout"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_malformed_evidence_structure(self):
        (self.root / "evidence.json").write_text(
            json.dumps({"schema_version": 1, "source": [], "files": []}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source metadata is malformed"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_foreign_workflow_evidence(self):
        self.evidence["source"]["workflow_ref"] = "miyako/other/.github/workflows/x.yml@refs/heads/main"
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "caller, run, policy or unsigned artifact"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_unsigned_bytes_disguised_as_signed(self):
        (self.root / "signed/datetime.exe").write_bytes(self.original)
        self.evidence["files"][0]["signed_sha256"] = hashlib.sha256(self.original).hexdigest()
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "failed verification"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_non_x64_pe(self):
        non_x64 = bytearray(self.signed)
        non_x64[68:70] = (0x14C).to_bytes(2, "little")
        (self.root / "signed/datetime.exe").write_bytes(bytes(non_x64))
        self.evidence["files"][0]["signed_sha256"] = hashlib.sha256(bytes(non_x64)).hexdigest()
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "failed verification"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_wrong_publisher_evidence(self):
        self.evidence["files"][0]["signature"]["subject"] = "CN=Unexpected Publisher"
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "failed verification"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_wrong_unsigned_artifact_digest(self):
        self.evidence["source"]["artifact_sha256"] = "f" * 64
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "caller, run, policy or unsigned artifact"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_wrong_reusable_workflow_sha(self):
        self.evidence["source"]["service_workflow_ref"] = (
            "miyako/4d-windows-signing/.github/workflows/sign-windows.yml@"
            "845f6be0e752fafe56e6e869b361bfc028e52ace")
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "caller, run, policy or unsigned artifact"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_unexpected_evidence_file_name(self):
        self.evidence["files"][0]["path"] = "other.exe"
        (self.root / "evidence.json").write_text(json.dumps(self.evidence), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unexpected executable"):
            sign_windows._verify_artifact_files(self.root, self.expected)

    def test_rejects_wrong_run_metadata(self):
        run = {
            "id": int(self.expected["run_id"]),
            "run_attempt": int(self.expected["run_attempt"]),
            "event": "workflow_dispatch",
            "path": ".github/workflows/windows-signing.yml",
            "head_branch": "main",
            "head_sha": self.expected["head_sha"],
            "repository": {"id": int(sign_windows.REPOSITORY_ID)},
        }
        sign_windows._verify_run(run, self.expected)
        run["path"] = ".github/workflows/foreign.yml"
        with self.assertRaisesRegex(ValueError, "expected manual main"):
            sign_windows._verify_run(run, self.expected)

    def test_rejects_wrong_signed_artifact_digest(self):
        artifact = {
            "id": int(self.expected["artifact_id"]),
            "expired": False,
            "name": f"windows-signed-{self.expected['run_id']}-{self.expected['run_attempt']}",
            "digest": self.expected["artifact_digest"],
            "workflow_run": {
                "id": int(self.expected["run_id"]),
                "head_sha": self.expected["head_sha"],
                "repository_id": int(sign_windows.REPOSITORY_ID),
            },
        }
        sign_windows._verify_artifact_metadata(artifact, self.expected)
        artifact["digest"] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(ValueError, "metadata"):
            sign_windows._verify_artifact_metadata(artifact, self.expected)

    def test_main_fails_closed_when_github_api_lookup_fails(self):
        env = {
            "GITHUB_RUN_ID": "12345",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_SHA": "a" * 40,
            "SIGNED_ARTIFACT_ID": "98765",
            "SIGNED_ARTIFACT_DIGEST": "sha256:" + "2" * 64,
            "UNSIGNED_ARTIFACT_ID": "67890",
            "UNSIGNED_ARTIFACT_DIGEST": "sha256:" + "1" * 64,
            "GITHUB_REPOSITORY": sign_windows.REPOSITORY,
            "GITHUB_WORKFLOW_REF": sign_windows.CALLER_WORKFLOWS[1],
            "GH_TOKEN": "test-token",
            "GITHUB_API_URL": "https://api.github.com",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
                sign_windows, "_get_json", side_effect=OSError("API unavailable")
        ), patch.object(sys, "argv",
                        ["sign_windows.py", "verify", "--download", str(self.root)]):
            self.assertEqual(sign_windows.main(), 1)

    def test_main_fails_closed_for_a_foreign_caller_workflow(self):
        env = {
            "GITHUB_REPOSITORY": sign_windows.REPOSITORY,
            "GITHUB_WORKFLOW_REF": "miyako/DateTime/.github/workflows/other.yml@refs/heads/main",
            "GH_TOKEN": "test-token",
            "GITHUB_API_URL": "https://api.github.com",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
                sys, "argv", ["sign_windows.py", "verify", "--download", str(self.root)]):
            self.assertEqual(sign_windows.main(), 1)


class RebindTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="datetime signing ")
        root = Path(self.temp.name)
        for name in ("cli", "scripts", "tests", ".github/workflows",
                     ".github/actions/cpp-environment"):
            (root / name).mkdir(parents=True)
        (root / "template.json").write_text(json.dumps({"cli": "datetime", "language": "cpp"}))
        (root / "package.json").write_text("{}")
        (root / "cli/main.cpp").write_text("int main() {}")
        for relative in ("scripts/build_cli.py", "scripts/build_icu.py",
                         "scripts/build_provenance.py", "scripts/measure_cli.py",
                         "scripts/sign_windows.py", "tests/cli-contract.json",
                         ".github/workflows/ci.yml", ".github/workflows/publish.yml",
                         ".github/workflows/windows-signing.yml",
                         ".github/actions/cpp-environment/action.yml", "scripts/bump_release.py",
                         "release-policy.json"):
            (root / relative).write_text("original build input")
        self.build = root / "build" / "windows-x64"
        self.build.mkdir(parents=True)
        self.executable = self.build / "datetime.exe"
        self.built = make_pe(b"built")
        self.executable.write_bytes(self.built)
        record(root, "windows-x64", self.executable, True, "synthetic")
        self.root = root
        self.signed = make_pe(b"signed")
        self.download = Path(self.temp.name) / "download"
        (self.download / "original").mkdir(parents=True)
        (self.download / "signed").mkdir()
        (self.download / "original/datetime.exe").write_bytes(self.built)
        (self.download / "signed/datetime.exe").write_bytes(self.signed)

    def tearDown(self):
        self.temp.cleanup()

    def evidence(self):
        return make_evidence(sign_windows.PUBLISHER_SUBJECT, self.built, self.signed)

    def write_evidence(self, evidence):
        (self.download / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")

    def test_rebind_stages_the_signed_executable_and_binds_provenance(self):
        self.write_evidence(self.evidence())
        status = sign_windows.rebind(self.root, self.download, self.evidence())
        self.assertEqual(status["binary_sha256"], hashlib.sha256(self.signed).hexdigest())
        self.assertEqual(status["windows_signing"]["original_binary_sha256"],
                         hashlib.sha256(self.built).hexdigest())
        self.assertEqual((self.build / "datetime.exe").read_bytes(), self.signed)
        evidence_bytes = (self.download / "evidence.json").read_bytes()
        self.assertEqual(
            (self.build / "datetime.exe.signing-evidence.json").read_bytes(), evidence_bytes)
        verify(self.root, "windows-x64", self.executable)

    def test_rebind_rejects_an_artifact_that_does_not_bind_the_built_binary(self):
        (self.download / "original/datetime.exe").write_bytes(make_pe(b"other"))
        self.write_evidence(self.evidence())
        with self.assertRaisesRegex(ValueError, "does not bind the built Windows CLI manifest"):
            sign_windows.rebind(self.root, self.download, self.evidence())

    def test_rebind_rejects_evidence_that_does_not_bind_the_signed_bytes(self):
        evidence = self.evidence()
        evidence["files"][0]["signed_sha256"] = hashlib.sha256(make_pe(b"other")).hexdigest()
        self.write_evidence(evidence)
        with self.assertRaisesRegex(ValueError, "does not bind the staged executable"):
            sign_windows.rebind(self.root, self.download, evidence)


class ManifestSigningBlockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="datetime manifest ")
        root = Path(self.temp.name)
        for name in ("cli", "scripts", "tests", ".github/workflows",
                     ".github/actions/cpp-environment"):
            (root / name).mkdir(parents=True)
        (root / "template.json").write_text(json.dumps({"cli": "datetime", "language": "cpp"}))
        (root / "package.json").write_text("{}")
        (root / "cli/main.cpp").write_text("int main() {}")
        for relative in ("scripts/build_cli.py", "scripts/build_icu.py",
                         "scripts/build_provenance.py", "scripts/measure_cli.py",
                         "scripts/sign_windows.py", "tests/cli-contract.json",
                         ".github/workflows/ci.yml", ".github/workflows/publish.yml",
                         ".github/workflows/windows-signing.yml",
                         ".github/actions/cpp-environment/action.yml", "scripts/bump_release.py",
                         "release-policy.json"):
            (root / relative).write_text("original build input")
        self.root = root
        self.executable = root / "datetime"
        self.executable.write_bytes(b"synthetic macos artifact")

    def tearDown(self):
        self.temp.cleanup()

    def manifest(self):
        return self.executable.with_name("build-manifest.json")

    def test_windows_signing_block_is_rejected_for_non_windows_targets(self):
        status = record(self.root, "macos-arm64", self.executable, False, "synthetic")
        status["windows_signing"] = {"original_binary_sha256": "a" * 64,
                                     "evidence_sha256": "b" * 64, "policy_sha": "c" * 40}
        self.manifest().write_text(json.dumps(status))
        with self.assertRaisesRegex(ValueError, "only valid for windows-x64"):
            verify(self.root, "macos-arm64", self.executable)

    def test_unsigned_manifest_remains_valid_without_the_block(self):
        record(self.root, "macos-arm64", self.executable, False, "synthetic")
        verify(self.root, "macos-arm64", self.executable)

    def test_incomplete_windows_signing_block_is_rejected(self):
        status = record(self.root, "macos-arm64", self.executable, False, "synthetic")
        status["windows_signing"] = {"original_binary_sha256": "short"}
        self.manifest().write_text(json.dumps(status))
        with self.assertRaisesRegex(ValueError, "only valid for windows-x64"):
            verify(self.root, "macos-arm64", self.executable)


if __name__ == "__main__":
    unittest.main()

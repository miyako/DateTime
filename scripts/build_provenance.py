"""Content identity for same-source CLI builds, independent of checkout directory."""
import hashlib
import json
from pathlib import Path
import re
import subprocess


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def source_digest(root):
    root = Path(root).resolve()
    files = [root / "template.json", root / "package.json"]
    files += [root / relative for relative in (
        "scripts/build_cli.py", "scripts/build_icu.py", "scripts/build_provenance.py",
        "scripts/measure_cli.py", "scripts/sign_windows.py", "tests/cli-contract.json",
        ".github/workflows/ci.yml",
        ".github/actions/cpp-environment/action.yml", ".github/workflows/publish.yml",
        ".github/workflows/windows-signing.yml",
        "scripts/bump_release.py", "release-policy.json",
    ) if (root / relative).is_file()]
    files += sorted(path for path in (root / "cli").rglob("*")
                    if path.is_file() and path.relative_to(root / "cli").parts[0] not in {"target", "build"})
    digest = hashlib.sha256()
    for path in files:
        if any(parent.is_symlink() for parent in [path, *path.parents]):
            raise ValueError("CLI source inputs must not traverse symlinks")
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def commit(root):
    result = subprocess.run(["git", "rev-parse", "--show-toplevel", "HEAD"], cwd=root, capture_output=True, text=True)
    if result.returncode:
        return None  # Disposable Use-this-template validation fixtures may have no .git.
    lines = result.stdout.splitlines()
    if len(lines) != 2 or Path(lines[0]).resolve() != Path(root).resolve():
        return None
    return lines[1]


def record(root, target, executable, tested, toolchain):
    status = {"schema": 1, "target": target, "source_sha256": source_digest(root),
              "commit": commit(root), "binary_sha256": sha256(executable),
              "execution": "passed" if tested else "not_run", "toolchain": toolchain}
    executable.with_name("build-manifest.json").write_text(json.dumps(status, indent=2) + "\n")
    return status


def verify(root, target, executable):
    manifest = executable.with_name("build-manifest.json")
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError("missing build-manifest.json; rebuild all targets from the current source")
    status = json.loads(manifest.read_text())
    if (status.get("target") != target or status.get("source_sha256") != source_digest(root)
            or status.get("commit") != commit(root) or status.get("binary_sha256") != sha256(executable)):
        raise ValueError("stale or mixed-source CLI build manifest: " + target)
    signing = status.get("windows_signing")
    if signing is not None:
        if target != "windows-x64":
            raise ValueError("windows_signing provenance is only valid for windows-x64: " + target)
        evidence = executable.with_name(executable.name + ".signing-evidence.json")
        if (not isinstance(signing, dict)
                or not isinstance(signing.get("original_binary_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", signing["original_binary_sha256"])
                or signing["original_binary_sha256"] == status["binary_sha256"]
                or not isinstance(signing.get("evidence_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", signing["evidence_sha256"])
                or not isinstance(signing.get("policy_sha"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", signing["policy_sha"])
                or not evidence.is_file() or evidence.is_symlink()
                or sha256(evidence) != signing["evidence_sha256"]):
            raise ValueError("invalid Windows signing provenance in the build manifest: " + target)
        try:
            record = json.loads(evidence.read_text(encoding="utf-8"))
            item = record["files"][0]
            signature = item["signature"]
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
            raise ValueError("Windows signing evidence is unreadable: " + target) from None
        if (not isinstance(signature, dict)
                or item.get("signed_sha256") != status["binary_sha256"]
                or item.get("original_sha256") != signing["original_binary_sha256"]
                or signature.get("valid") is not True
                or signature.get("timestamped") is not True):
            raise ValueError("Windows signing evidence does not bind the staged executable: " + target)
    return status

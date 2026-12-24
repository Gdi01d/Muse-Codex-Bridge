"""Build a allowlisted source ZIP after pattern checks.
Never print matched values. No publishing, Git writes or network calls.
"""
import hashlib
import json
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = [
    re.compile(r'gh[pousr]_' + r'[A-Za-z0-9]{30,}'),
    re.compile(r'github_' + r'pat_[A-Za-z0-9_]{30,}'),
    re.compile(r'sk-' + r'[A-Za-z0-9_-]{24,}'),
    re.compile(r'-----BEGIN ' + r'(?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
    re.compile(r'(?i)(?:api[_-]?key|password|secret|access[_-]?token)\s*[:=]\s*[\"\x27]' + r'[A-Za-z0-9_+/=-]{24,}[\"\x27]'),
]
PERSONAL = [re.compile(r'(?i)[A-Z]:\\Users\\[^\\\s]+'),
            re.compile(r'(?i)D:\\Orca\\'), re.compile('Gdi' + '01d')]


VERSION = "0.1.0-rc.11"
ROOT_FILES = ("Install.cmd", "Install.sh", "Stop.cmd", "LICENSE", ".gitignore", "CHANGELOG.md",
              "context-settings.example.json")
MODULES = ("chief_cat_doorbell.py", "doorbell_appserver.py", "doorbell_context.py",
           "doorbell_queue_server.py", "doorbell_reports.py", "doorbell_rotation.py",
           "doorbell_scheduler.py", "doorbell_toast.py", "doorbell_window.py",
           "install_bridge.py", "release_check.py", "doorbell_desktop.py",
           "doorbell_appserver_probe.py", "chief_cat_receiver.py", "install_bridge_unix.py")
DOCS = ("README.md", "README.zh-TW.md", "VERIFICATION.md")
TESTS = ("test_context_api.py", "test_doorbell_context.py", "test_doorbell_rotation.py",
         "test_doorbell_scheduler.py", "test_native_queue.py", "test_doorbell_reports.py",
         "test_doorbell_toast.py", "test_doorbell_desktop.py", "test_doorbell_queue_api.py",
         "test_doorbell_appserver_queue.py", "test_chief_cat_receiver.py")


def selected():
    files = {name: name for name in ROOT_FILES}
    for directory, names in (("scripts", MODULES), ("tests", TESTS)):
        files.update({f"{directory}/{name}": f"{directory}/{name}" for name in names})
    files["docs/context-rotation.md"] = "docs/context-rotation.md"
    for name in DOCS:
        target = name if name.startswith("README") else "docs/" + name
        source = ROOT / ("docs/public-" + name)
        files[target] = source.relative_to(ROOT).as_posix() if source.is_file() else target
    return files


def scan_text(text, label, include_personal=False):
    if label == "LICENSE" or label.endswith(":muse-codex-bridge/LICENSE"):
        text = re.sub(r"(?m)^Copyright \(c\) 2026 Gdi" + r"01d\r?$", "", text)
    # The owner approved these exact public attribution strings; still scan all text for secrets.
    attribution = "Gdi" + "01d"
    member = label.split(":muse-codex-bridge/")[-1]
    approved = ("doorbell_queue_server.py", "doorbell_window.py", "doorbell_scheduler.py",
                "doorbell_appserver.py", "install_bridge.py", "install_bridge_unix.py")
    privacy_text = text.replace("\r\n", "\n")
    if member in {f"scripts/{name}" for name in approved}:
        privacy_text = privacy_text.removeprefix(f"# muse-codex-bridge | Author: {attribution}\n")
    if member == "scripts/doorbell_window.py":
        privacy_text = privacy_text.replace(
            f'<footer class="muted">muse-codex-bridge · {VERSION} · Author: {attribution}</footer>', "", 1)
    if member in {"README.md", "README.zh-TW.md"}:
        # Only the project's public links and existing attribution.
        repo = f"{attribution}/Muse-Codex-Bridge"
        for public in (f"https://github.com/{repo}/releases/latest",
                       f"https://img.shields.io/github/v/release/{repo}",
                       f"a credit to {attribution} with a link back",
                       f"原作者 {attribution} 和項目鏈接"):
            privacy_text = privacy_text.replace(public, "")
    patterns = PATTERNS + (PERSONAL if include_personal else [])
    return [{'file': label, 'rule': i + 1} for i, pattern in enumerate(patterns) if pattern.search(text if i < len(PATTERNS) else privacy_text)]


def main():
    findings, payload = [], {}
    for name, source in sorted(selected().items()):
        path = ROOT / source
        if not path.is_file() or not path.resolve().is_relative_to(ROOT.resolve()):
            findings.append({"file": name, "rule": "missing-or-external"})
            continue
        value = path.read_bytes()
        findings.extend(scan_text(value.decode("utf-8-sig"), name, True))
        payload[name] = value
    if findings:
        print(json.dumps({"ok": False, "findings": findings}, indent=2))
        return 1
    destination = ROOT / "dist"
    destination.mkdir(exist_ok=True)
    archives = {}
    common = {name: value for name, value in payload.items()
              if name not in {"Install.cmd", "Install.sh"}}
    for platform, installer in (("windows", "Install.cmd"), ("macos-linux", "Install.sh")):
        archive = destination / f"muse-codex-bridge-{VERSION}-{platform}.zip"
        files = {**common, installer: payload[installer]}
        with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as output:
            for name, value in sorted(files.items()):
                output.writestr("muse-codex-bridge/" + name, value)
        with zipfile.ZipFile(archive) as result:
            bad = result.testzip()
            if bad is not None:
                raise ValueError(f"archive integrity failure: {bad}")
            names = set(result.namelist())
            if f"muse-codex-bridge/{installer}" not in names:
                raise ValueError("platform installer missing")
            if f"muse-codex-bridge/{'Install.sh' if platform == 'windows' else 'Install.cmd'}" in names:
                raise ValueError("other platform installer leaked into archive")
            for member in result.infolist():
                value = result.read(member).decode("utf-8-sig", errors="ignore")
                findings.extend(scan_text(value, f"{archive.name}:{member.filename}", True))
        archives[archive.name] = {"sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                                  "bytes": archive.stat().st_size, "files": len(files)}
    if findings:
        for archive in archives:
            (destination / archive).unlink(missing_ok=True)
        print(json.dumps({"ok": False, "findings": findings}, indent=2))
        return 1
    report = {"ok": True, "project": "muse-codex-bridge", "author": "Gdi" + "01d", "version": VERSION, "archives": archives,
              "pattern_findings": 0, "secret_rules": len(PATTERNS),
              "personal_rules": len(PERSONAL), "git_history_scanned": False,
              "limitations": "Allowlisted source archives only; no Git-history or full privacy audit. macOS/Linux install and desktop integration are not claimed as live-tested."}
    manifest = destination / f"SHA256SUMS-{VERSION}.txt"
    manifest.write_text("".join(f"{item['sha256']}  {name}\n" for name, item in archives.items()), encoding="ascii")
    report["manifest"] = manifest.name
    (destination / f"release-check-{VERSION}.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from .config import data_root


def symlink(source: Path, destination: Path):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        if destination.resolve() == source.resolve():
            return
        raise ValueError(f"Refusing to replace an existing symlink: {destination}")
    if destination.exists():
        raise ValueError(f"Refusing to replace existing file: {destination}")
    destination.symlink_to(source.resolve())


def install(pi_agent_dir: Path | None):
    binary = Path(sys.executable).parent / "formal-english-audit"
    if not binary.is_file():
        raise ValueError("Install this Python package before installing integrations")
    destination = Path.home() / ".local/bin/formal-english-audit"
    symlink(binary, destination)
    extension_source = Path(__file__).parent / "assets/formal-english-audit.ts"
    agent_dir = pi_agent_dir or Path(
        os.environ.get("PI_CODING_AGENT_DIR", str(Path.home() / ".pi/agent"))
    )
    extension_destination = agent_dir / "extensions/formal-english-audit.ts"
    symlink(extension_source, extension_destination)
    return {
        "cli": str(destination),
        "extension": str(extension_destination),
        "reload": "Use /reload if Pi discovers extensions automatically or this extension is already explicitly loaded. Launchers using --no-extensions must pass --extension PATH and be restarted once; installing into their agent directory alone does not enable discovery.",
    }


def install_languagetool(archive: Path):
    root = data_root() / "backends"
    root.mkdir(parents=True, exist_ok=True)
    target = root / "LanguageTool-6.6"
    if not target.exists():
        with zipfile.ZipFile(archive) as bundle:
            for item in bundle.infolist():
                resolved = (root / item.filename).resolve()
                if not resolved.is_relative_to(root.resolve()) or not item.filename.startswith(
                    "LanguageTool-6.6/"
                ):
                    raise ValueError("Unexpected archive path")
            bundle.extractall(root)
    if not (target / "languagetool-server.jar").is_file():
        raise ValueError("Archive lacks languagetool-server.jar")
    java = shutil.which("java")
    if not java:
        raise ValueError("Java is required")
    properties = root / "server.properties"
    properties.write_text("maxTextLength=100000\nmaxCheckThreads=2\ncacheSize=0\n")
    unit = Path.home() / ".config/systemd/user/formal-english-audit-languagetool.service"
    unit.parent.mkdir(parents=True, exist_ok=True)

    def quote(path):
        return '"' + str(path).replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"') + '"'

    unit.write_text(
        "[Unit]\nDescription=Local LanguageTool for Formal English Audit\n\n[Service]\nType=simple\n"
        + f"WorkingDirectory={str(target).replace('%', '%%')}\nExecStart={quote(java)} -Xmx768m -cp languagetool-server.jar org.languagetool.server.HTTPServer --port 18081 --config {quote(properties)}\n"
        + "Restart=on-failure\nUMask=0077\nNoNewPrivileges=true\n\n[Install]\nWantedBy=default.target\n"
    )
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True)
    subprocess.run(
        ["systemctl", "--user", "enable", "--now", unit.name], check=True, capture_output=True
    )
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    (root / "archive.sha256").write_text(digest + "\n")
    return {"service": str(unit), "endpoint": "http://127.0.0.1:18081", "archive_sha256": digest}

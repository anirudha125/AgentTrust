#!/usr/bin/env python3
"""Publish a renewed AgentTrust IP certificate and reload only its TLS container."""

import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import time
from ipaddress import IPv4Address
from pathlib import Path


def run(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True)


def main():
    ip, directory = str(IPv4Address(sys.argv[1])), Path(sys.argv[2])
    lineage = Path(os.environ["RENEWED_LINEAGE"])
    if not directory.is_absolute() or directory.is_symlink() or directory.stat().st_uid != 0 or directory == Path("/"):
        raise RuntimeError("Invalid TLS directory")
    os.umask(0o077)
    with (directory / ".renew.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        publish(ip, directory, lineage)


def publish(ip, directory, lineage):
    certificate, key = str(lineage / "fullchain.pem"), str(lineage / "privkey.pem")
    run("openssl", "verify", "-purpose", "sslserver", "-verify_ip", ip, "-untrusted", certificate, certificate)
    run("openssl", "x509", "-in", certificate, "-checkend", "3600", "-noout")
    if run("openssl", "x509", "-in", certificate, "-pubkey", "-noout").stdout != run("openssl", "pkey", "-in", key, "-pubout").stdout:
        raise RuntimeError("Certificate and key mismatch")
    target = "agenttrust-demo-1"
    label = '{{index .Config.Labels "com.docker.compose.project"}}/{{index .Config.Labels "com.docker.compose.service"}}'
    mount = '{{range .Mounts}}{{if eq .Destination "/run/agenttrust-tls"}}{{.Source}}{{end}}{{end}}'
    identity = run("docker", "inspect", "-f", label, target, check=False)
    if identity.returncode or identity.stdout.strip() != b"agenttrust/demo":
        raise RuntimeError("AgentTrust Compose service identity is unavailable")
    mounted = run("docker", "inspect", "-f", mount, target).stdout.decode().strip() == str(directory)
    current = directory / "current"
    previous = os.readlink(current) if current.is_symlink() else None
    if previous and (Path(previous).name != previous or not previous.startswith("release.") or not mounted):
        raise RuntimeError("Unexpected TLS mount or previous certificate path")
    release = Path(tempfile.mkdtemp(prefix="release.", dir=directory))
    try:
        os.chown(release, 0, 10001)
        release.chmod(0o750)
        for source, name in ((certificate, "fullchain.pem"), (key, "privkey.pem")):
            output = release / name
            shutil.copyfile(source, output)
            os.chown(output, 0, 10001)
            output.chmod(0o640)
    except Exception:
        shutil.rmtree(release)
        raise

    def select(name):
        link = release / ".next"
        link.symlink_to(name)
        link.replace(current)

    def restart():
        run("docker", "restart", "--time", "15", target)
        for _ in range(20):
            if run("docker", "exec", target, "python", "public_guided.py", "--healthcheck", check=False).returncode == 0:
                return
            time.sleep(2)
        raise RuntimeError("AgentTrust failed its trusted TLS health check")

    select(release.name)
    if mounted:
        try:
            restart()
        except Exception:
            if previous:
                select(previous)
                restart()
            raise


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"AgentTrust certificate deployment failed ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(1)

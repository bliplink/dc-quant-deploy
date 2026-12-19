"""Bind a Dockerfile FROM to the exact local base read by the build."""
import re
import subprocess
import sys


def verify_base(tag, digest):
    resolved = subprocess.check_output(
        ['docker', 'image', 'inspect', '-f', '{{.Id}}', tag], text=True, timeout=30).strip()
    if resolved != digest:
        raise ValueError("Mac Demo build base changed during image preparation")


def local_base(digest):
    # BuildKit interprets raw sha256:<id> as a Docker Hub repository and tag.
    if not re.fullmatch('sha256:[0-9a-f]{64}', digest):
        raise ValueError("Expected a full Docker image ID")
    tag = 'local/otc-mac-build-base:' + digest[7:]
    subprocess.run(['docker', 'image', 'tag', digest, tag], check=True, timeout=30)
    verify_base(tag, digest)
    return tag


if __name__ == '__main__':
    print(local_base(sys.argv[1]))

#!/bin/sh
set -eu
cd "$(dirname "$0")/../.."
: "${TRIVY_IMAGE:?Set an immutable Trivy image digest}"
case "$TRIVY_IMAGE" in *@sha256:*) ;; *) exit 2;; esac
working_dir=$(mktemp -d)
trap 'rm -rf -- "$working_dir"' EXIT HUP INT TERM
.venv/bin/python - <<'PY' > "$working_dir/images"
import os
import yaml
from deploy.operations import DIGEST, ROOT, Operations
ops = Operations(os.getenv("GOVTIC_ENV_FILE", str(ROOT / ".env")))
config = yaml.safe_load(ops.compose("config"))
images = {service["image"] for service in config["services"].values()}
images.add(ops.env["RESTIC_IMAGE"])
for image in sorted(images):
    if not DIGEST.fullmatch(image):
        raise ValueError("All production images must use immutable digests")
    print(image)
PY
mkdir "$working_dir/cache"
scan_failed=0
while IFS= read -r image; do
  podman save --format docker-archive -o "$working_dir/image.tar" "$image"
  if ! podman run --rm --userns=keep-id --security-opt=no-new-privileges --cap-drop=all \
    -v "$working_dir:/scan:ro,Z" -v "$working_dir/cache:/cache:Z" \
    "$TRIVY_IMAGE" image --input /scan/image.tar --cache-dir /cache --timeout 20m \
    --scanners vuln --severity HIGH,CRITICAL --exit-code 1; then
    scan_failed=1
  fi
  rm "$working_dir/image.tar"
done < "$working_dir/images"
[ "$scan_failed" -eq 0 ]

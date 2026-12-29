#!/usr/bin/env bash
# Build the three images (fakeco-services:dev, fakeco-web:dev,) and save them to .build/fakeco-images.tar.gz,
# for a cluster without a registry (import it with `k3s ctr -n k8s.io images import`).
# DOCKER="sudo docker" when your user may not use the Docker socket.
# FAKECO_VERSION is the build id that every service reports as service.version. Unset, it is the git commit, with -dirty-<UTC time> when tracked
# files have uncommitted changes, or build-<UTC time> outside a git checkout, so each build gets a version of its own. Both images are also tagged with it.
set -euo pipefail
cd "$(dirname "$0")/.."
DOCKER=${DOCKER:-docker}
stamp=$(date -u +%Y%m%d%H%M%S)
if [ -z "${FAKECO_VERSION:-}" ]; then
  if commit=$(git rev-parse --short=12 HEAD 2>/dev/null); then
    FAKECO_VERSION=$commit
    if [ -n "$(git status --porcelain --untracked-files=no)" ]; then FAKECO_VERSION="$commit-dirty-$stamp"; fi
  else
    FAKECO_VERSION="build-$stamp"
  fi
fi
echo "build id (service.version): $FAKECO_VERSION"
python3 scripts/render_services.py
$DOCKER build -q --build-arg FAKECO_VERSION="$FAKECO_VERSION" -t fakeco-services:dev -t "fakeco-services:$FAKECO_VERSION" services
$DOCKER build -q -t fakeco-web:dev -t "fakeco-web:$FAKECO_VERSION" web
mkdir -p .build
$DOCKER save fakeco-services:dev "fakeco-services:$FAKECO_VERSION" fakeco-web:dev "fakeco-web:$FAKECO_VERSION" | gzip -1 > .build/fakeco-images.tar.gz
ls -lh .build/fakeco-images.tar.gz

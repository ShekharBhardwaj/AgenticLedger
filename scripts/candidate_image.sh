#!/usr/bin/env bash
# Inspect and test the same offline OCI archive that the release job promotes.
set -euo pipefail
mode=${1:?test or publish}
archive=${2:?absolute directory containing candidate.tar}
expected=${3:?expected BuildKit digest}
# Skopeo v1.25.1-immutable (the rolling stable digest can disappear).
tool=quay.io/skopeo/stable@sha256:497c4983a5dd1bfb85d953edabb534f6d34ddee7db19871d45a3f8eff0173281
src=oci-archive:/archive/candidate.tar
mount="$archive:/archive"
actual=$(docker run --rm -v "$mount:ro" "$tool" inspect --raw "$src" | sha256sum)
test "sha256:${actual%% *}" = "$expected"

case "$mode" in
  test)
    for arch in amd64 arm64; do
      image="ledger:verify-${GITHUB_RUN_ID:-$$}-$arch"
      docker run --rm -v "$mount" "$tool" --override-arch "$arch" copy \
        "$src" "docker-archive:/archive/import-$$-$arch.tar:$image"
      docker load -i "$archive/import-$$-$arch.tar"
      test "$(docker image inspect "$image" --format '{{.Architecture}}')" = "$arch"
      bash scripts/smoke_image.sh "$image" "linux/$arch" "${4:-dist}"
    done
    ;;
  publish)
    test "${GITHUB_REF_TYPE:-}" = tag
    config="${DOCKER_CONFIG:-$HOME/.docker}/config.json"
    while IFS= read -r tag; do
      test -n "$tag"
      docker run --rm -v "$mount:ro" -v "$config:/auth.json:ro" "$tool" copy \
        --dest-authfile /auth.json --all --preserve-digests "$src" "docker://$tag"
    done <<< "${TAGS:?pass the release tags}"
    ;;
  *) echo "Expected test or publish" >&2; exit 2 ;;
esac

#!/usr/bin/env bash
# qq_container.sh: the container-image adapter's helper (recipes). Needs docker with buildx.
#
#   qq_container.sh build   OUT TAG DOCKERFILE CONTEXT PLATFORMS
#       build the image for every platform (comma-separated), export it as an OCI layout tarball
#       to OUT/<TAG>.oci.tar and write its index digest to OUT/<TAG>.digest; pushes nothing
#   qq_container.sh package OUT TAG DOCKERFILE CONTEXT PLATFORMS IMAGE
#       build the same and push it to IMAGE by digest only (no tag: channels tag it later);
#       write IMAGE@sha256:... to OUT/<TAG>.ref
#   qq_container.sh serve   TAG DOCKERFILE CONTEXT PORT CONTAINER_PORT
#       build for this machine, run it with CONTAINER_PORT published on 127.0.0.1:PORT, and remove
#       the container when this script is told to stop
#
# build and package run on a docker-container builder named qq-recipes, created if missing.
set -euo pipefail

die() { echo "qq: $*" >&2; exit 2; }
command -v docker >/dev/null || die "docker is not installed"
docker buildx version >/dev/null 2>&1 || die "docker buildx is not installed"

mode=${1:-}; shift || true
case "$mode" in
  build|package)
    [ $# -ge 5 ] || die "usage: $0 $mode OUT TAG DOCKERFILE CONTEXT PLATFORMS${mode/build/}${mode/package/ IMAGE}"
    out=$1 tag=$2 dockerfile=$3 context=$4 platforms=$5
    mkdir -p "$out"
    meta="$out/$tag.$mode.json"
    if [ "$mode" = build ]; then
      output="type=oci,dest=$out/$tag.oci.tar"
    else
      [ $# -eq 6 ] || die "package needs IMAGE"
      output="type=image,name=$6,push-by-digest=true,name-canonical=true,push=true"
    fi
    # The docker driver can export OCI or several platforms only with the containerd image store,
    # which many machines (GitHub's runners among them) do not turn on. A docker-container
    # builder of our own works the same everywhere.
    builder=qq-recipes
    docker buildx inspect "$builder" >/dev/null 2>&1 \
      || docker buildx create --name "$builder" --driver docker-container >/dev/null
    docker buildx build --builder "$builder" --file "$dockerfile" --platform "$platforms" --provenance=false \
      --metadata-file "$meta" --output "$output" "$context"
    digest=$(sed -n 's/.*"containerimage.digest": *"\(sha256:[0-9a-f]\{64\}\)".*/\1/p' "$meta" | head -n1)
    [ -n "$digest" ] || die "buildx wrote no image digest to $meta"
    if [ "$mode" = build ]; then
      echo "$digest" > "$out/$tag.digest"
      echo "qq: built $tag $digest for $platforms"
    else
      echo "$6@$digest" > "$out/$tag.ref"
      echo "qq: pushed $6@$digest"
    fi
    ;;
  serve)
    [ $# -eq 5 ] || die "usage: $0 serve TAG DOCKERFILE CONTEXT PORT CONTAINER_PORT"
    tag=$1 dockerfile=$2 context=$3 port=$4 cport=$5
    name="qq-$tag-$port"
    image="qq-local/$tag:$port"
    docker buildx build --file "$dockerfile" --load --tag "$image" "$context"
    docker rm -f "$name" >/dev/null 2>&1 || true
    cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
    trap 'cleanup; exit 143' TERM INT
    trap cleanup EXIT
    docker run --rm --init --name "$name" -p "127.0.0.1:$port:$cport" -e "PORT=$cport" "$image" &
    wait $!
    ;;
  *) die "usage: $0 build|package|serve ..." ;;
esac

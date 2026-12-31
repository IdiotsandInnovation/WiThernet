#!/bin/sh
# Runs the network integration test as real root inside a throwaway privileged
# container (its own network namespace; host cgroup namespace so nftables'
# cgroup matching sees real paths - it only creates/removes "withernet-itest").
#
#   tests/integration/run.sh              test the source tree
#   tests/integration/run.sh --deb FILE   install FILE in the container and test that
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
docker build -q -t withernet-itest "$HERE" >/dev/null
if [ "${1:-}" = "--deb" ]; then
    DEB="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"
    exec docker run --rm --privileged --cgroupns=host -v "$ROOT:/src:ro" -v "$DEB:/pkg.deb:ro" \
        -e WITHERNET_BIN=/usr/bin/withernet withernet-itest sh -c \
        'apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends /pkg.deb >/dev/null 2>&1 && sh /src/tests/integration/netns_test.sh'
fi
exec docker run --rm --privileged --cgroupns=host -v "$ROOT:/src:ro" \
    withernet-itest sh /src/tests/integration/netns_test.sh

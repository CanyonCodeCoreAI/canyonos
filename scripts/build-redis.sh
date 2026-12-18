#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only
#
# Build Valkey's server with TLS and OpenSSL linked in statically, packed as one `redis-server`
# in <out-dir>/canyonos-redis-<platform>.tar.gz for the CLI to download. Linux builds a static
# musl binary in Alpine, so it runs on any distribution whatever its glibc.
#
# Usage: scripts/build-redis.sh macos-arm64|macos-x86_64|linux-x86_64|linux-arm64 <out-dir>
set -euo pipefail

# Stay on 9.0: from 9.1 Valkey finds its Lua engine with dlopen, which a static binary lacks.
VALKEY_VERSION=9.0.8
VALKEY_SHA256=bd14f6fb0ee8d5c0e7e78073ef9cb24168bddebbe1b0fbf057e1b8d4f342b585
ALPINE_IMAGE=alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf

platform=$1
mkdir -p "$2"
out=$(cd "$2" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

curl -fsSL -o "$work/valkey.tar.gz" "https://github.com/valkey-io/valkey/archive/refs/tags/$VALKEY_VERSION.tar.gz"
echo "$VALKEY_SHA256  $work/valkey.tar.gz" | shasum -a 256 -c -
mkdir "$work/src" "$work/bin"

case $platform in
  macos-*)
    brew install openssl@3
    ssl=$(brew --prefix openssl@3)
    tar -xzf "$work/valkey.tar.gz" -C "$work/src" --strip-components=1
    # Naming the .a files keeps the linker off OpenSSL's dylibs.
    make -C "$work/src" -j"$(sysctl -n hw.ncpu)" BUILD_TLS=yes OPENSSL_PREFIX="$ssl" \
      LIBSSL_LIBS="$ssl/lib/libssl.a" LIBCRYPTO_LIBS="$ssl/lib/libcrypto.a" valkey-server
    cp "$work/src/src/valkey-server" "$work/bin/redis-server"
    ;;
  linux-*)
    arch=${platform#linux-}
    docker run --rm -i --platform "linux/${arch/x86_64/amd64}" "$ALPINE_IMAGE" sh -euc '
      apk add --no-cache build-base linux-headers openssl-dev openssl-libs-static >&2
      mkdir /src && tar -xzf - -C /src --strip-components=1
      make -C /src -j"$(nproc)" BUILD_TLS=yes LDFLAGS=-static valkey-server >&2
      strip /src/src/valkey-server
      cat /src/src/valkey-server' < "$work/valkey.tar.gz" > "$work/bin/redis-server"
    chmod +x "$work/bin/redis-server"
    ;;
esac

tar -czf "$out/canyonos-redis-$platform.tar.gz" -C "$work/bin" redis-server

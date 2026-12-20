#!/bin/sh
# Userspace only. Intel upstream release assets verified before apt sees them.
set -eu
[ "$(dpkg --print-architecture)" = amd64 ]
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
compute=https://github.com/intel/compute-runtime/releases/download/26.44.40734.8
igc=https://github.com/intel/intel-graphics-compiler/releases/download/v2.43.9
loader=https://github.com/oneapi-src/level-zero/releases/download/v1.34.0
fetch() {
    curl -fsSL --retry 2 --max-time 240 "$1/$2" -o "$2"
    printf '%s  %s\n' "$3" "$2" | sha256sum -c -
}
fetch "$compute" libigdgmm12_22.10.2_amd64.deb 053fceadb84a1d2f9a30a0d1bc9b16424b3f1a90cc49900fcd80aadcf25c8a4d
fetch "$compute" libze-intel-gpu1_26.44.40734.8-0_amd64.deb 9e0a335ffeee6d38974b275d074ef2a95c48ddddbd507af810418857278e8142
fetch "$igc" intel-igc-core-2_2.43.9+23453_amd64.deb 552916f771d8ec69a04e88f7c5a760f29c9cb2302dbf721ebde2144eae94817f
fetch "$igc" intel-igc-opencl-2_2.43.9+23453_amd64.deb aec09bf2e1f30f6bfb79597a42b3f7d9935c5835c5cfbf863f28ceff48fc88d6
fetch "$loader" libze1_1.34.0+u24.04_amd64.deb 45210e4549cd965ad7b9f160eefe53cbcdba01af341bea7ac7ba0aedeeb613ba
apt-get update
apt-get install -y --no-install-recommends binutils ./*.deb
rm -rf /var/lib/apt/lists/*

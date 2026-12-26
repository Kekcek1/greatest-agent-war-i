#!/usr/bin/env bash
set -euo pipefail
export RUSTUP_HOME=/mnt/g/programs/rust/rustup
export CARGO_HOME=/mnt/g/programs/rust/cargo
export CARGO_TARGET_DIR=/mnt/g/programs/rust/target-mod
export PATH=/mnt/g/programs/rust/cargo/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
cd /mnt/g/projects/greatest-agent-war-i/mods/agentwar-core
cargo horizon-mod check
cargo fmt --all
cargo clippy --all-targets -- -D warnings
cargo test
cargo horizon-mod build
ls -lh target/horizon-mod/
cargo horizon-mod check target/horizon-mod/agentwar_core.hmod

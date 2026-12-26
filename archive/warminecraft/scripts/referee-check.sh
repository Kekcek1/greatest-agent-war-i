#!/usr/bin/env bash
set -euo pipefail
export RUSTUP_HOME=/mnt/g/programs/rust/rustup
export CARGO_HOME=/mnt/g/programs/rust/cargo
export CARGO_TARGET_DIR=/mnt/g/programs/rust/target-referee
export PATH=/mnt/g/programs/rust/cargo/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
cd /mnt/g/projects/greatest-agent-war-i/referee
cargo fmt --all
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
cargo build --release -p aw-referee
ls -lh /mnt/g/programs/rust/target-referee/release/agentwar-referee

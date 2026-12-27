# rust-analyzer-rustup

Rust language server (requires rust-analyzer via rustup).

## Purpose

Provides Rust Language Server Protocol (LSP) intelligence (`.rs`) for Claude Code with Cargo build scripts and procedural macro support enabled.

## Prerequisites & Command

- **Prerequisite:** [Rust / rustup](https://rustup.rs/) with `rust-analyzer` installed (`rustup component add rust-analyzer`)
- **LSP Command (`.lsp.json`):** `rust-analyzer` (stdio transport), started through `launch.sh`

`launch.sh` skips `PATH` entries that belong to the open project (its own folders, `node_modules/.bin`, `.venv`, and empty or relative entries), so they can't supply the `rust-analyzer` that runs or the `cargo` and `rustc` that it calls. It also drops variables such as `CARGO`, `RUSTC`, `CARGO_HOME` and `RUSTUP_TOOLCHAIN` when they point into the project, directly or through a link, and makes relative ones that point elsewhere absolute. An empty `CARGO_HOME` or `RUSTUP_HOME` is dropped too, because rust-analyzer reads an empty `CARGO_HOME` as the current folder. It needs `/bin/sh` (macOS or Linux).

Exception: when the session is opened in your home directory or above it, `launch.sh` keeps entries and variables under that folder, because per-user installs such as `~/.cargo/bin` live there. Only `node_modules/.bin`, virtual environment, and empty or relative `PATH` entries are skipped then, along with variables that point into the first two.

Known limit: `launch.sh` checks folders, not each program in them, so a symlink in an outside `PATH` folder or in Cargo's `bin` folder that resolves into the project is still followed.

This doesn't make an untrusted Rust project safe to open. rust-analyzer [assumes that all code is trusted](https://rust-analyzer.github.io/book/security.html): it runs the project's build scripts and procedural macros, and the project's `rust-toolchain.toml` and `.cargo/config.toml` can still choose the toolchain or compiler.

## Installation

```bash
claude plugin install rust-analyzer-rustup@personal-claude-marketplace
```

## Verification

```bash
rust-analyzer --version
```

`/lsp-status` also checks that `cargo` and `rustc` can be found. They may be in `~/.cargo/bin` without being in `PATH`, because rust-analyzer looks there too.


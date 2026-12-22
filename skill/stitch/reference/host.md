# Host mode: without Docker

`stitch` normally builds and runs everything in Docker. In **host mode** it runs directly on the
machine instead. Use it where Docker is not available and the machine is already isolated: a cloud
sandbox, a CI runner, a VM, or a container without a Docker daemon.

```sh
export STITCH_BACKEND=host      # or add --host to each command
stitch setup --lang cpp
stitch build && stitch probe
```

> **Host mode isolates nothing.** The library, its build scripts and every program the fuzzer
> generates run as your user, with your files, network and environment variables. A fuzzed function
> that deletes a path or runs a command does so for real. Only use it on a machine you can throw away.

`stitch` never switches to host mode by itself, and a project cannot turn it on: only the flag or the
environment variable does.

## What the machine needs

Linux, `python3` 3.11 or newer, and `cargo` (rustup) to build the fuzzing engine once. `stitch setup`
checks the rest and lists what is missing:

| Language | Tools |
|---|---|
| `cpp` | clang with compiler-rt, LLVM tools (Ubuntu: `clang libclang-rt-18-dev llvm lld`) |
| `python` | Python 3.12 or newer, with `venv` |
| `javascript` | Node.js 22 or newer, `npm` |
| `java` | JDK 21 or newer (plus Maven or Gradle if the library's build uses it) |
| `go` | Go 1.22 or newer |
| `rust` | the nightly toolchain that `stitch setup` names, `llvm` |
| `ruby` | Ruby 3.3 or newer, built with YJIT |

`swift` and `objc` need Docker.

The versions are the machine's, not the pinned ones of the Docker images, so results can differ
between machines. `[project] stitch_version` still pins the runtime and the engine.

## The library build: [host]

The project's `Dockerfile` is not used. `[host] build` in `stitch.toml` is the shell command that
builds the library, usually the `RUN` lines of the Dockerfile:

```toml
[host]
build = "cmake -B build -DBUILD_SHARED_LIBS=OFF && cmake --build build -j$(nproc)"
env = { FOO = "1" }       # optional: the Dockerfile's ENV lines
```

It runs with `sh -e` in a private copy of the source (your checkout is not touched). `CC` and `CXX`
are the instrumenting wrappers, as in the image. Each revision and each change to the source, the
command or `[host] env` gets its own build, so `--rev` and `stitch bisect` work.

Install system packages yourself, before `stitch build`. Do not put `apt-get` in `[host] build`: it
runs again for every revision.

`stitch init` writes a `[host]` section for the languages above.

### Paths

Keep the container paths in `stitch.toml`: the same file works in both modes. In `[host]`, in
`stitch.toml` values such as `cflags` and `classpath`, and in `stitch shell -- CMD`, host mode replaces
them with the real directories:

| Path | In host mode |
|---|---|
| `/src` | the copy of the library source (`$STITCH_SRC`) |
| `/deps` | an empty directory to install into (`$STITCH_DEPS`) |
| `/project` | the project directory (`$STITCH_PROJECT_DIR`) |
| `/stitch` | the STITCH++ runtime (`$STITCH_HOME`) |

Only text in `stitch.toml` and commands is replaced. A script that names `/src` itself must use the
environment variables. The project directory and the cache path must not contain spaces.

Where each language looks for the library:

- **Python:** `pip install` goes into a virtual environment made for the build.
- **JavaScript:** `/deps/node_modules`, so `cd /deps && npm install /src` (the Dockerfile uses `/opt`).
- **Java:** jars in `/deps`.
- **Ruby:** `gem install` goes into a gem directory made for the build.
- **C/C++, Go, Rust:** `/src`, as in Docker.

## What is different

- `stitch repro` and `stitch report` still write Docker reproducers, from the project's
  `Dockerfile`, but do not verify them. Run their `run.sh` on a machine with Docker before you send one.
  `stitch write` and `stitch try` work fully, so shrinking a crash needs no Docker.
- `stitch shell` opens a shell on the machine with the build's environment.
- Campaigns are background processes. `stitch status` and `stitch stop` work as usual. They end when
  the sandbox does.
- `[docker]` keys do not apply, except `context_files`: a change to one of them rebuilds the library.
- Builds are in `~/.cache/stitch/host` (`STITCH_CACHE` moves it). It is safe to delete when no campaign runs.

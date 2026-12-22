"""Host mode: build and run without Docker, for machines that are already a sandbox.

Selected with `stitch --host ...` or STITCH_BACKEND=host, never automatically: the library and
every program the fuzzer generates run directly on this machine, as the calling user.

docker.py calls into this module, so the rest of the CLI does not know the difference. What an
image is in Docker is a directory here:

  <cache>/host/engine-<hash>/                     engine build outputs
  <cache>/host/toolchains/<lang>-<hash>/stitch/   what a language image has in /stitch
  <cache>/host/projects/<name>-<id>/<ident>-<key>/  a "project image": the library built at one revision
      src/          copy of the library source          (/src in a container)
      deps/         where the build installs things     (/deps)
      image.json    written last: the build is complete

Harness configuration and the commands the CLI runs name container paths (/src, /deps, /project,
/stitch, /tmp). `Paths.localize` rewrites them to the directories above.
"""
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .project import STITCH_HOME

PREFIX = "host:"  # images, base tags and "containers" of this backend start with it
LANGUAGES = ("cpp", "python", "javascript", "java", "go", "rust", "ruby")
RUST_NIGHTLY = "nightly-2025-06-15"  # as languages/rust/Dockerfile
JACOCO = "0.8.12"                    # as languages/java/Dockerfile
_LLVM = ("clang", "clang++", "llvm-symbolizer", "llvm-ar", "llvm-nm", "llvm-ranlib", "llvm-cov", "llvm-profdata",
         "llvm-cxxfilt", "lld", "ld.lld")


def _error(msg):
    from .docker import DockerError
    return DockerError(msg)


def enabled() -> bool:
    b = os.environ.get("STITCH_BACKEND", "").strip().lower()
    if b not in ("", "docker", "host"):
        raise _error(f"unknown STITCH_BACKEND '{b}' (docker or host)")
    return b == "host"


def owns(name) -> bool:
    return str(name or "").startswith(PREFIX)


def cache() -> Path:
    return Path(os.environ.get("STITCH_CACHE", Path.home() / ".cache" / "stitch")).expanduser().resolve() / "host"


def _say(msg):
    print(f"[stitch] {msg}", file=sys.stderr, flush=True)


# =============================================================================================
# tools the host must have
# =============================================================================================
def _output(*cmd, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", env=env)
    except OSError:
        return ""
    return r.stdout + r.stderr if r.returncode == 0 else ""


def check():
    if platform.system() != "Linux":
        raise _error("host mode needs Linux (the engine and the runtimes are built for it); use Docker here")
    bad = [str(d) for d in (cache(),) if not _safe(d)]
    if bad:
        raise _error(f"host mode cannot use the cache directory {bad[0]}: its path has spaces or special characters "
                     "(set STITCH_CACHE)")


def _safe(path) -> bool:
    return re.fullmatch(r"[\w./+@%=,~-]+", str(path)) is not None


def _version(text):
    m = re.search(r"(\d+)\.(\d+)", text)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _llvm(tool):
    """`tool`, or its newest versioned name (clang-18)."""
    if shutil.which(tool):
        return shutil.which(tool)
    found = [w for v in range(30, 13, -1) for w in [shutil.which(f"{tool}-{v}")] if w]
    return found[0] if found else None


def missing_tools(lang) -> list:
    """What the host lacks to build and run harnesses of `lang` (empty: everything is there)."""
    need = []

    def tool(name, why):
        if not shutil.which(name):
            need.append(f"{name}: {why}")

    py = _output("python3", "-c", "import sys; print('%d.%d' % sys.version_info[:2])")
    if _version(py) < (3, 11):
        need.append("python3 >= 3.11: runs the build scripts")
    if not (shutil.which("cargo") or _engine_built()):
        need.append("cargo (rustup): builds the fuzzing engine")
    if lang == "cpp":
        if not (_llvm("clang") and _llvm("clang++")):
            need.append("clang with compiler-rt (Ubuntu: clang libclang-rt-18-dev llvm lld): sanitizers and coverage")
        elif not _links_asan():
            need.append("compiler-rt for clang (Ubuntu: libclang-rt-<version>-dev) and libstdc++: "
                        "clang++ -fsanitize=address does not link a program")
        if not _llvm("llvm-symbolizer"):
            need.append("llvm-symbolizer (Ubuntu: llvm): readable stack traces")
    elif lang == "python":
        if _version(py) < (3, 12):
            need.append("python3 >= 3.12: coverage uses sys.monitoring")
        if not _output("python3", "-c", "import venv, ensurepip; print('ok')"):
            need.append("the venv module (Ubuntu: python3-venv)")
    elif lang == "javascript":
        if _version(_output("node", "--version")) < (22, 0):
            need.append("node >= 22")
        tool("npm", "installs the runtime's dependencies")
    elif lang == "java":
        if _version(re.sub(r"^.*?javac ", "", _output("javac", "-version"), flags=re.S) + ".0") < (21, 0):
            need.append("a JDK >= 21 (javac, java, jar)")
    elif lang == "go":
        if _version(_output("go", "version")) < (1, 22):
            need.append("go >= 1.22")
    elif lang == "rust":
        env = {**os.environ, "RUSTUP_TOOLCHAIN": RUST_NIGHTLY}
        lib = _output("rustc", "--print", "sysroot", env=env).strip()
        if not lib or not list(Path(lib).glob("lib/rustlib/*/bin/llvm-profdata")):
            need.append(f"the Rust toolchain {RUST_NIGHTLY}: rustup toolchain install {RUST_NIGHTLY} --profile minimal "
                        "--component llvm-tools")
        for t in ("llvm-symbolizer", "llvm-cxxfilt"):
            if not _llvm(t):
                need.append(f"{t} (Ubuntu: llvm)")
    elif lang == "ruby":
        if _version(_output("ruby", "--version")) < (3, 3):
            need.append("ruby >= 3.3 (3.4 is what the Docker image has)")
        elif not _output("ruby", "--yjit", "-e", "puts 1"):
            need.append("a ruby built with YJIT")
    return need


def _links_asan():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "a.cpp").write_text("#include <string>\nint main() { return std::string().size(); }\n")
        r = subprocess.run([_llvm("clang++"), "-fsanitize=address", f"{d}/a.cpp", "-o", f"{d}/a"], capture_output=True)
        return r.returncode == 0


# =============================================================================================
# engine and language toolchains
# =============================================================================================
def _engine_dir() -> Path:
    from .docker import engine_hash
    return cache() / f"engine-{engine_hash()}"


def _engine_built():
    return (_engine_dir() / "bin" / "stitch-engine").exists()


def _logged(cmd, log: Path, what, **kw):
    """Run a build step with its output in `log`; on failure raise with the end of it."""
    with open(log, "a") as f:
        r = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)
    if r.returncode != 0:
        tail = log.read_text(errors="replace").splitlines()[-60:]
        raise _error(f"{what} failed (full log: {log}):\n" + "\n".join(tail))


def _new_log(name) -> Path:
    from .docker import build_log
    log = build_log(name)
    log.write_text("")
    return log


def ensure_engine(rebuild=False) -> Path:
    from .docker import _build_lock
    d = _engine_dir()
    with _build_lock(d.name):
        if rebuild or not _engine_built():
            log = _new_log("host-engine")
            _say(f"building the STITCH++ engine (once per version, a few minutes; log: {log})")
            with tempfile.TemporaryDirectory(prefix="stitch-engine-") as t:
                src = Path(t) / "engine"
                shutil.copytree(STITCH_HOME / "engine", src, ignore=shutil.ignore_patterns("target"))
                env = {**os.environ, "CARGO_TARGET_DIR": f"{t}/target"}
                for k in ("RUSTFLAGS", "RUSTUP_TOOLCHAIN"):  # rust-toolchain.toml names the version
                    env.pop(k, None)
                _logged(["cargo", "build", "--release", "--locked"], log, "building the engine", cwd=src, env=env)
                (d / "lib").mkdir(parents=True, exist_ok=True)
                (d / "bin").mkdir(exist_ok=True)
                for f in ("libstitch_engine.a", "libstitch_engine.so"):
                    shutil.copy2(f"{t}/target/release/{f}", d / "lib" / f)
                shutil.copy2(f"{t}/target/release/stitch-engine", d / "bin" / "stitch-engine")  # last: complete
    return d


def _home(lang) -> Path:
    """What a language image has in /stitch. (The path ends in /stitch: report parsing recognizes
    runtime frames by /stitch/<lang>/.)"""
    from .docker import base_hash
    return cache() / "toolchains" / f"{lang}-{base_hash(lang)}" / "stitch"


def _check_lang(lang):
    if lang not in LANGUAGES:
        raise _error(f"host mode does not support {lang} yet (supported: {', '.join(LANGUAGES)}); use Docker")


def base_tag(lang, sanitizers, cov=False) -> str:
    from .docker import base_hash
    san = "+".join(sanitizers) if sanitizers else "none"
    return f"{PREFIX}{lang}:{base_hash(lang)}:{san}" + (":cov" if cov else "")


def ensure_base(lang, sanitizers, rebuild=False, cov=False) -> str:
    from .docker import _build_lock
    check()
    _check_lang(lang)
    home = _home(lang)
    done = home.parent / "complete"
    if rebuild or not done.exists():
        need = missing_tools(lang)
        if need:
            raise _error(f"host mode needs these tools for {lang} harnesses:\n" + "\n".join(f"  - {n}" for n in need))
        engine = ensure_engine(rebuild)
        with _build_lock(f"host-{home.parent.name}"):
            if rebuild or not done.exists():
                log = _new_log(f"host-{lang}")
                _say(f"preparing the {lang} toolchain (once per version; log: {log})")
                shutil.rmtree(home.parent, ignore_errors=True)
                _stage(lang, home, engine, log)
                done.write_text("")
    if lang == "java":
        _fetch_jacoco(home)
    return base_tag(lang, sanitizers, cov)


def _stage(lang, home: Path, engine: Path, log: Path):
    """The COPY and RUN steps of languages/<lang>/Dockerfile."""
    src = STITCH_HOME / "languages" / lang
    ignore = shutil.ignore_patterns("node_modules", "__pycache__", "target", "*.pyc")
    runtime = {"cpp": "runtime", "python": "python", "javascript": "javascript/node_modules/stitch", "java": "java/runtime",
               "go": "go/stitch", "rust": "rust/stitch", "ruby": "ruby"}[lang]
    shutil.copytree(src / "runtime", home / runtime, ignore=ignore)
    shutil.copytree(src / "bin", home / "bin")
    shutil.copytree(engine / "lib", home / "lib")
    shutil.copy2(engine / "bin" / "stitch-engine", home / "bin" / "stitch-engine")
    if lang == "ruby":
        (home / "bin" / "stitch-rb").symlink_to(home / "ruby" / "bin" / "stitch-rb")
    for d in (home / "bin", home / "ruby" / "bin"):
        for f in d.glob("*"):
            f.chmod(0o755)
    # unversioned names for LLVM tools installed as clang-18 etc.
    (home / "tools").mkdir()
    for t in _LLVM:
        if not shutil.which(t) and _llvm(t):
            (home / "tools" / t).symlink_to(_llvm(t))
    if lang == "javascript":
        _logged(["npm", "install", "--omit=dev", "--no-audit", "--no-fund"], log, "installing the JavaScript runtime",
                cwd=home / runtime)
    if lang == "java":
        with tempfile.TemporaryDirectory(prefix="stitch-java-") as t:
            files = sorted(str(f) for f in (home / runtime / "src").rglob("*.java"))
            _logged(["javac", "-g", "-parameters", "--add-exports", "java.base/jdk.internal.org.objectweb.asm=ALL-UNNAMED",
                     "-d", f"{t}/classes", *files], log, "compiling the Java runtime")
            Path(t, "manifest.txt").write_text("Premain-Class: stitch.rt.Agent\n")
            _logged(["jar", "cfm", str(home / "java" / "stitch.jar"), f"{t}/manifest.txt", "-C", f"{t}/classes", "."],
                    log, "packing the Java runtime")


def _fetch_jacoco(home: Path):
    """JaCoCo is only needed by `stitch cov`: without network everything else still works."""
    base = "https://repo1.maven.org/maven2/org/jacoco"
    for name, url in (("jacocoagent.jar", f"{base}/org.jacoco.agent/{JACOCO}/org.jacoco.agent-{JACOCO}-runtime.jar"),
                      ("jacococli.jar", f"{base}/org.jacoco.cli/{JACOCO}/org.jacoco.cli-{JACOCO}-nodeps.jar")):
        dst = home / "java" / name
        if dst.exists():
            continue
        tmp = dst.with_name(f"{name}.{os.getpid()}.tmp")
        try:
            with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
            tmp.rename(dst)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            _say(f"could not download {name} ({e}): `stitch cov` will not work until it can")
            return


# =============================================================================================
# paths and environment
# =============================================================================================
class Paths:
    """Where the container paths are for one project image."""

    def __init__(self, project, image_dir: Path, lang, tmp=None):
        self.dir = image_dir
        self.root, self.src, self.deps, self.home = project.root, image_dir / "src", image_dir / "deps", _home(lang)
        self.map = {"src": self.src, "deps": self.deps, "project": self.root, "stitch": self.home}
        if tmp:
            self.map["tmp"] = Path(tmp)
        # an absolute path that starts with one of the names: not part of a longer path or word,
        # except right after a compiler option (-I/src, -L/src/build)
        self.re = re.compile(r"(?:(?<![\w./})*-])|(?<=[\s\"'=,]-[IL])|(?<=^-[IL])|(?<=-isystem)|(?<=-iquote)|(?<=-include))"
                             r"/(%s)(?![\w.-])" % "|".join(self.map))

    def localize(self, text: str) -> str:
        return self.re.sub(lambda m: str(self.map[m.group(1)]), text)


def environment(project, paths: Paths, meta, tmp=None) -> dict:
    """The ENV of the language image and of the project's [host] env."""
    lang, home = meta["language"], paths.home
    env = dict(os.environ)
    env.pop("STITCH_CONFIG", None)
    path = [home / "bin", home / "tools"]
    env.update(STITCH_HOME=str(home), STITCH_LANGUAGE=lang, STITCH_SRC=str(paths.src), STITCH_DEPS=str(paths.deps),
               STITCH_PROJECT_DIR=str(paths.root), STITCH_SANITIZERS=meta["sanitizers"])
    if tmp:
        env.update(TMPDIR=str(tmp), STITCH_TMPDIR=str(tmp))
    if meta.get("coverage"):
        env["STITCH_COVERAGE"] = "1"
    if lang in ("cpp", "rust") and _llvm("llvm-symbolizer"):
        env["ASAN_SYMBOLIZER_PATH"] = _llvm("llvm-symbolizer")
    if lang == "cpp":
        env.update(CC=str(home / "bin" / "stitch-cc"), CXX=str(home / "bin" / "stitch-cxx"))
    elif lang == "python":
        path.append(paths.dir / "venv" / "bin")
        env.update(VIRTUAL_ENV=str(paths.dir / "venv"), PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYTHONHOME", None)
    elif lang == "javascript":
        env["NODE_PATH"] = f"{paths.deps}/node_modules:{home}/javascript/node_modules"
    elif lang == "go":
        env["GOFLAGS"] = "-mod=mod"
    elif lang == "rust":
        env.update(RUSTUP_TOOLCHAIN=RUST_NIGHTLY, STITCH_ENGINE_LIB=str(home / "lib" / "libstitch_engine.so"))
    elif lang == "ruby":
        path.append(paths.deps / "gems" / "bin")
        env["GEM_HOME"] = str(paths.deps / "gems")
    env["PATH"] = ":".join([*map(str, path), env.get("PATH", "/usr/local/bin:/usr/bin:/bin")])
    for k, v in (project.cfg["host"].get("env") or {}).items():
        env[k] = paths.localize(str(v))
    return env


# =============================================================================================
# project images
# =============================================================================================
def _dir(image) -> Path:
    return Path(image[len(PREFIX):])


def _meta(image):
    try:
        return json.loads((_dir(image) / "image.json").read_text())
    except (OSError, ValueError):
        return None


def image_exists(image) -> bool:
    m = _meta(image)
    return m is not None and _home(m["language"]).is_dir()


def created(image):
    m = _meta(image)
    return datetime.fromtimestamp(m["built"], timezone.utc) if m else None


def _fingerprint(d: Path):
    """Changes when a file below d does (names, sizes, modes and times; not .git or .stitch)."""
    h = hashlib.sha1()
    for root, dirs, files in os.walk(d):
        dirs[:] = sorted(x for x in dirs if x not in (".git", ".stitch"))
        for f in sorted(files):
            p = os.path.join(root, f)
            st = os.lstat(p)
            h.update(f"{os.path.relpath(p, d)}\0{st.st_size}\0{st.st_mtime_ns}\0{st.st_mode}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def build_image(project, base, src_dir: Path, ident, no_cache=False, quiet=False, variant="") -> str:
    from .docker import _build_lock
    from .templates import HOST_BUILD
    lang = project.language
    script = project.cfg["host"].get("build")
    if script is None:
        raise _error(f"stitch.toml has no [host] build: the shell command that builds the library without Docker\n"
                     f"(what the Dockerfile does after COPY, run in /src). For example:\n\n[host]\nbuild = {HOST_BUILD[lang]}")
    if not _safe(project.root):
        raise _error(f"host mode cannot use the project directory {project.root}: its path has spaces or special characters")
    parts = base[len(PREFIX):].split(":")
    meta = {"language": lang, "sanitizers": parts[2].replace("+", ","), "coverage": parts[3:] == ["cov"]}
    extra = [project.root / f for f in project.cfg["docker"].get("context_files") or []]
    key = hashlib.sha1(json.dumps([base, script, project.cfg["host"].get("env"), _fingerprint(src_dir),
                                   [_fingerprint(f) if f.is_dir() else f.read_text(errors="replace") if f.exists() else None
                                    for f in extra]], sort_keys=True).encode()).hexdigest()[:10]
    pdir = cache() / "projects" / f"{project.name}-{hashlib.sha1(str(project.root).encode()).hexdigest()[:8]}"
    name = f"{ident}{'-' + variant if variant else ''}-{key}"
    d = pdir / name
    image = f"{PREFIX}{d}"
    with _build_lock(f"host-{pdir.name}-{name}"):
        if image_exists(image) and not no_cache:
            return image
        log = _new_log(f"{project.name}-{ident}" + (f"-{variant}" if variant else "") + "-host")
        if not quiet:
            _say(f"building the library on this machine: {d} (log: {log})")
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        shutil.copytree(src_dir, d / "src", symlinks=True, ignore=shutil.ignore_patterns(".stitch", ".stitch-complete"))
        (d / "deps").mkdir()
        paths = Paths(project, d, lang)
        env = environment(project, paths, meta)
        if lang == "python":
            _logged(["python3", "-m", "venv", str(d / "venv")], log, "creating the Python environment")
            site = next((d / "venv" / "lib").glob("python3*/site-packages"))
            (site / "stitch-runtime.pth").write_text(f"{paths.home}/python\n")
            try:
                _logged(["pip", "install", "coverage>=7.6,<8"], log, "installing coverage", env=env)
            except Exception:
                _say(f"could not install the coverage package (log: {log}): `stitch cov` will not work")
        _logged(["sh", "-e", "-c", paths.localize(script)], log, "the library build ([host] build in stitch.toml)",
                cwd=d / "src", env=env)
        (d / "image.json").write_text(json.dumps({**meta, "base": base, "built": time.time()}))
    if ident == "local":
        _prune(project, pdir, f"local{'-' + variant if variant else ''}-", keep=d)
    return image


def _prune(project, pdir: Path, prefix, keep: Path):
    """Each edit of a local checkout makes a new build: drop the older ones no campaign uses."""
    used = {keep.name}
    for f in (project.state_dir / "campaigns").glob("*/campaign.json"):
        try:
            used.add(Path(json.loads(f.read_text()).get("image") or "").name)
        except ValueError:
            pass
    for old in pdir.glob(prefix + "*"):
        if re.fullmatch(re.escape(prefix) + r"[0-9a-f]{10}", old.name) and old.name not in used:
            shutil.rmtree(old, ignore_errors=True)


# =============================================================================================
# running commands
# =============================================================================================
def _prepare(project, image, tmp, extra_env=None):
    """(paths, env) to run a command in `image`."""
    meta = _meta(image)
    if meta is None:
        raise _error(f"{image} does not exist any more: run `stitch build`")
    paths = Paths(project, _dir(image), meta["language"], tmp)
    env = environment(project, paths, meta, tmp)
    # stitch-build reads stitch.toml through this copy, with host paths
    conf = Path(tmp) / "stitch.toml"
    conf.write_text(Paths(project, _dir(image), meta["language"]).localize((project.root / "stitch.toml").read_text()))
    env["STITCH_CONFIG"] = str(conf)
    env.update({k: str(v) for k, v in (extra_env or {}).items()})
    return paths, env


def _kill_group(pid, sig=signal.SIGKILL):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def run(project, image, cmd, *, name=None, detach=False, capture=False, timeout=None, env=None, workdir=None, tty=False,
        extra_mounts=()):
    """Run `cmd` in its own process group and private temporary directory, both gone afterwards."""
    tmp = tempfile.mkdtemp(prefix="stitch-run-")
    paths = proc = None
    try:
        paths, full_env = _prepare(project, image, tmp, env)
        args = [paths.localize(c) for c in cmd]
        cwd = paths.localize(workdir or "/project")
        if detach:  # the wrapper removes the temporary directory when the command ends by itself
            args = ["sh", "-c", '"$@"; rc=$?; rm -rf "$TMPDIR"; exit $rc', "sh", *args]
        out = subprocess.DEVNULL if detach else subprocess.PIPE if capture else None
        proc = subprocess.Popen(args, cwd=cwd, env=full_env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, text=True,
                                errors="replace", start_new_session=True)
        if name:
            Path(name[len(PREFIX):]).write_text(json.dumps({"pid": proc.pid, "start": _start_time(proc.pid), "tmp": tmp}))
        if detach:
            return subprocess.CompletedProcess(args, 0, "", "")
        try:
            o, e = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as ex:
            _kill_group(proc.pid)
            ex.stdout, ex.stderr = proc.communicate()
            raise
        return subprocess.CompletedProcess(args, proc.returncode if proc.returncode >= 0 else 128 - proc.returncode, o, e)
    finally:
        if not (detach and proc):
            if proc:
                _kill_group(proc.pid)  # processes the command left behind
                proc.wait()
            shutil.rmtree(tmp, ignore_errors=True)


def shell(project, image, cmd):
    """Replace this process with a command (or a shell) in the environment of `image`."""
    tmp = _dir(image) / "shell"
    tmp.mkdir(exist_ok=True)
    paths, env = _prepare(project, image, tmp)
    # no private temporary directory: nothing would remove it
    env.pop("TMPDIR", None)
    env.pop("STITCH_TMPDIR", None)
    del paths.map["tmp"]
    paths.re = Paths(project, paths.dir, _meta(image)["language"]).re
    os.chdir(project.root)
    args = [paths.localize(c) for c in cmd] or ["bash"]
    if not cmd:
        _say(f"host mode: this is a shell on this machine. /src is {paths.src} ($STITCH_SRC), /deps is {paths.deps} ($STITCH_DEPS)")
    try:
        os.execvpe(args[0], args, env)
    except OSError as e:
        raise _error(f"cannot run {shlex.quote(args[0])}: {e.strerror}")


# =============================================================================================
# "containers": the process group of a campaign, recorded in <campaign>/host.json
# =============================================================================================
def container_name(campaign_dir: Path) -> str:
    return f"{PREFIX}{campaign_dir}/host.json"


def _start_time(pid):
    """Start time of a live process (kernel ticks), or None. With the pid it names one process:
    pids are reused."""
    try:
        f = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return None if f[0] in ("Z", "X") else int(f[19])


def _record(name):
    try:
        return json.loads(Path(name[len(PREFIX):]).read_text())
    except (OSError, ValueError):
        return None


def container_state(name):
    r = _record(name)
    if not r:
        return None
    return {"Running": r["start"] is not None and _start_time(r["pid"]) == r["start"], "Pid": r["pid"]}


def stop(name, grace=5):
    r = _record(name)
    if not r or not container_state(name)["Running"]:
        return
    _kill_group(r["pid"], signal.SIGTERM)
    end = time.time() + grace
    while time.time() < end and container_state(name)["Running"]:
        time.sleep(0.1)
    _kill_group(r["pid"])
    shutil.rmtree(r["tmp"], ignore_errors=True)


def remove(name):
    stop(name, grace=0)
    Path(name[len(PREFIX):]).unlink(missing_ok=True)


# =============================================================================================
# coverage
# =============================================================================================
def virtual_lcov(project, image, text, sources: Path) -> str:
    """lcov text with container paths (SF:/src/..., SF:/project/...), as the coverage summary expects
    them, and the copied library files in `sources` moved to match."""
    paths = Paths(project, _dir(image), _meta(image)["language"])
    for name in ("project", "src", "deps"):
        real = str(paths.map[name])
        text = text.replace(f"SF:{real}/", f"SF:/{name}/")
        copied = sources / real.lstrip("/")
        if name != "project" and copied.is_dir():
            shutil.move(str(copied), str(sources / name))
    for root, _, _ in os.walk(sources, topdown=False):
        try:
            os.rmdir(root)  # only the directories that are empty now
        except OSError:
            pass
    return text

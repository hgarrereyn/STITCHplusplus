"""Which sanitizers a harness can be built with ([build] sanitizers), and their run options.

The flags themselves are languages/cpp/bin/stitch-flags (C/C++, Objective-C) and the stitch-build of
each language."""
import difflib

# UndefinedBehaviorSanitizer's groups and single checks (clang 18). `vptr` and `function` are off:
# they need RTTI for every type and matching prototypes, which C libraries do not have.
UBSAN = frozenset("""undefined integer nullability implicit-conversion implicit-integer-truncation
    implicit-integer-arithmetic-value-change alignment array-bounds bool bounds builtin enum
    float-cast-overflow float-divide-by-zero implicit-integer-sign-change
    implicit-signed-integer-truncation implicit-unsigned-integer-truncation integer-divide-by-zero
    nonnull-attribute null nullability-arg nullability-assign nullability-return object-size
    pointer-overflow return returns-nonnull-attribute shift shift-base shift-exponent
    signed-integer-overflow unreachable unsigned-integer-overflow unsigned-shift-base vla-bound""".split())
EXCLUSIVE = ("address", "memory", "thread")  # each needs its own memory layout

SUPPORTED = {
    "cpp": UBSAN | set(EXCLUSIVE),
    # MemorySanitizer needs everything instrumented, GNUstep and libobjc2 included
    "objc": UBSAN | {"address", "thread"},
    "rust": {"address"},
    "swift": {"address"},
}
ALIASES = {"asan": "address", "ubsan": "undefined", "msan": "memory", "tsan": "thread", "lsan": "leak"}
WHY = {
    "leak": "programs end without freeing every object, so leaks are not checked while fuzzing",
    "vptr": 'it needs RTTI in the whole library ("undefined" leaves it out)',
    "function": 'it reports C callbacks with other prototypes ("undefined" leaves it out)',
}


def normalize(value) -> tuple:
    """The list from stitch.toml: a list, one comma-separated string, or nothing ("none")."""
    if isinstance(value, str):
        value = value.split(",")
    return tuple(s for s in (str(v).strip() for v in value or ()) if s and s != "none")


def error(language, sanitizers):
    """Why a harness cannot be built with these sanitizers, or None."""
    ok = SUPPORTED.get(language)
    if ok is None:  # languages that run on their own runtime ignore the setting
        return None
    names = ", ".join(f'"{s}"' for s in ("address", "undefined", "memory", "thread", "integer") if s in ok)
    for s in sanitizers:
        if s in ok:
            continue
        msg = f'stitch.toml: the sanitizer "{s}" is not supported for {language}'
        if s in WHY:
            msg += f": {WHY[s]}"
        elif s in ALIASES:
            msg += f': clang calls it "{ALIASES[s]}"'
        else:
            near = difflib.get_close_matches(s, ok, 1)
            msg += f' (did you mean "{near[0]}"?)' if near else ""
        return msg + f"\n  sanitizers for {language}: {names}" + (", or a single UBSan check" if "undefined" in ok else "")
    both = [s for s in EXCLUSIVE if s in sanitizers]
    if len(both) > 1:
        return (f'stitch.toml: the sanitizers "{both[0]}" and "{both[1]}" cannot be combined: each needs its own '
                "memory layout. Use one, or fuzz a second copy of the project with the other")
    if language == "swift" and not sanitizers:
        return "stitch.toml: Swift harnesses are always built with AddressSanitizer: use sanitizers = [\"address\"]"
    return None


def image_lines(sanitizers) -> list:
    """Dockerfile lines after `FROM <language image>` that make its compiler wrappers use these
    sanitizers: the library must be built with the same ones as the harness."""
    san = ",".join(sanitizers) or "none"
    if san == "address":
        return []  # what the language images are set to
    return [f"ENV STITCH_SANITIZERS={san}"] + (["RUN /stitch/bin/stitch-msan-libcxx"] if "memory" in sanitizers else [])


def docker_run_args(sanitizers) -> list:
    """`docker run` options a program built with these sanitizers needs. ThreadSanitizer and
    MemorySanitizer restart the program without address randomization when their memory layout does
    not fit (often, with vm.mmap_rnd_bits=32, the default of recent kernels); Docker's default
    seccomp profile refuses that (the personality system call), and the program would abort."""
    return ["--security-opt", "seccomp=unconfined"] if {"thread", "memory"}.intersection(sanitizers) else []


def run_env(sanitizers, leaks=False) -> dict:
    """Environment of a program that runs without the STITCH++ runtime (which has the same settings,
    see __asan_default_options in runtime.cpp): the first error aborts, with a stack."""
    common = "abort_on_error=1:symbolize=1:allocator_may_return_null=1:handle_abort=1"
    env = {"ASAN_OPTIONS": f"{common}:detect_stack_use_after_return=0:malloc_context_size=10:detect_leaks={1 if leaks else 0}"}
    if UBSAN.intersection(sanitizers):
        env["UBSAN_OPTIONS"] = f"{common}:print_stacktrace=1:halt_on_error=1"
    if not sanitizers:
        # the coverage flag that links the library's hooks brings UBSan's runtime, whose signal
        # handlers would report a crash that is a plain signal in the harness
        env["UBSAN_OPTIONS"] = ":".join(f"handle_{s}=0" for s in ("segv", "sigbus", "sigfpe", "sigill", "abort"))
    if "memory" in sanitizers:
        env["MSAN_OPTIONS"] = f"{common}:malloc_context_size=10"
    if "thread" in sanitizers:
        env["TSAN_OPTIONS"] = f"{common}:halt_on_error=1:atexit_sleep_ms=0"
    return env


def run_env_str(sanitizers, leaks=False) -> str:
    """run_env() as `A=x B=y`, for a shell command or a Dockerfile ENV (no value needs quotes)."""
    return " ".join(f"{k}={v}" for k, v in run_env(sanitizers, leaks).items())

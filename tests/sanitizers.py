#!/usr/bin/env python3
"""Test every supported sanitizer combination, and runtime UBSan edge cases.

    tests/sanitizers.py              every compiled language with sanitizer configs (cpp, objc, rust)
    tests/sanitizers.py cpp          C/C++ sanitizer matrix + runtime UBSan unit test + diagnostics
    tests/sanitizers.py cpp --only memory,undefined    one combination ("none": no sanitizer)
    tests/sanitizers.py objc         Objective-C sanitizer matrix
    tests/sanitizers.py rust         Rust without ASan

Default `["address"]` is already covered end-to-end by tests/smoke.sh and tests/languages.py;
this suite exercises the other supported sanitizer combinations so runtime/header/CLI bugs under
UBSan or sanitizer-free builds are caught in CI.
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STITCH = str(ROOT / "bin" / "stitch")
sys.path.insert(0, str(ROOT / "cli"))
from stitch_fuzz import cli as stitch_cli  # noqa: E402
from stitch_fuzz import docker as stitch_docker  # noqa: E402
from stitch_fuzz import reports as stitch_reports  # noqa: E402
from stitch_fuzz import sanitizers as stitch_sanitizers  # noqa: E402

# language -> list of sanitizer lists to verify (beyond default ["address"])
MATRIX = {
    "cpp": [
        ["address", "undefined"],
        ["undefined"],
        ["address", "integer"],
        ["memory", "undefined"],
        ["thread"],
        [],
    ],
    "objc": [
        ["address", "undefined"],
        ["undefined"],
        ["thread"],
        [],
    ],
    "rust": [
        [],
    ],
}

# C++ runtime + standalone header unit test exercising zero-length / null-pointer edge cases under
# Clang UBSan (-fsanitize=address,undefined -fno-sanitize-recover=undefined).
CPP_RUNTIME_UBSAN_TEST = r"""
#include <cstdio>
#include <cstdint>
#include <string>
#include <vector>
#include "stitch.h"
#include "stitch_abi.h"

STITCH_DATATYPE(KvText);
STITCH_DECODER(KvText, [](stitch::Source& s) {
    std::string out;
    while (s.more()) out += (s.coin(0.3) ? s.token() : s.str(8)) + "=" + s.str(12) + "\n";
    return out;
});

STITCH_DATATYPE(EmptyDt);
STITCH_DECODER(EmptyDt, [](stitch::Source&) { return std::string(""); });

STITCH_DATATYPE(NoSpanDt);
STITCH_DECODER(NoSpanDt, [](stitch::Source& s) {
    uint8_t x = s.u8();
    return std::string(1, (char)('a' + (x % 26)));
});

int main() {
    stitch_init_once();
    int dt_kv = stitch::detail::datatype_id("KvText");
    int dt_empty = stitch::detail::datatype_id("EmptyDt");
    int dt_nospan = stitch::detail::datatype_id("NoSpanDt");
    uint8_t out[256];
    uint32_t spans[3 * 64];
    uint32_t items[4 * 64];

    // 1. stitch_decode returning an empty vector (v.data() == nullptr)
    uint8_t stop[1] = {0};
    if (stitch_decode(dt_kv, stop, 1, out, sizeof(out)) != 0) return 1;

    // 2. stitch_generate hitting synthesized length-0 strings across many seeds
    for (uint64_t seed = 0; seed < 500; seed++) {
        (void)stitch_generate(dt_kv, seed, nullptr, 0, out, sizeof(out));
    }

    // 3. blob_inner non-synthesized with length 0 / exhausted buffer
    uint8_t short_ch[2] = {1, 0};
    (void)stitch_decode(dt_kv, short_ch, 2, out, sizeof(out));

    // 4. stitch_generate with decoder drawing 0 bytes (empty buf)
    if (stitch_generate(dt_empty, 1, nullptr, 0, out, sizeof(out)) != 0) return 2;

    // 5. stitch_decode_spans with no spans recorded
    if (stitch_decode_spans(dt_nospan, stop, 1, spans, 64) != 0) return 3;

    // 6. stitch_decode_items with no loops recorded
    if (stitch_decode_items(dt_nospan, stop, 1, items, 64) != 0) return 4;

    // 7. stitch.h load_le and Raw::decode with (nullptr, 0)
    if (stitch::U32::decode(nullptr, 0, 0).value() != 0) return 5;
    struct Pair { int a, b; };
    auto raw = stitch::Raw<Pair>::decode(nullptr, 0, 0);
    if (raw->a != 0 || raw->b != 0) return 6;

    // 8. Empty Source and decode_param with (nullptr, 0)
    stitch::Source s(nullptr, 0, 0);
    if (!s.bytes(16).empty()) return 7;
    if (!stitch::detail::decode_param(-1, nullptr, 0, 0, 16).empty()) return 8;

    // 9. stitch_dict_add with empty token
    stitch_dict_add(dt_kv, nullptr, 0);
    printf("runtime ubsan checks passed\n");
    return 0;
}
"""

CPP_STANDALONE_UBSAN_TEST = r"""
#include <cstdio>
#include "stitch_standalone.h"

int main() {
    stitch::Source s(nullptr, 0);
    if (s.u32() != 0) return 1;
    if (!s.bytes(16).empty()) return 2;
    if (!s.fixed(4).size()) return 3;
    stitch::Bytes<16> b(nullptr, 0);
    if (!b.empty()) return 4;
    struct S { int x; };
    stitch::Raw<S> r(nullptr, 0);
    if (r->x != 0) return 5;
    printf("standalone ubsan checks passed\n");
    return 0;
}
"""

CPP_UB_REPRO = r"""
extern "C" {
#include <kv.h>
}
int main() {
    kv_store* st = kv_load("k=#!x");
    if (st) kv_free(st);
    return 0;
}
"""


# One bug per sanitizer that only this sanitizer reports: (a plain program for `stitch try`, its kind)
CPP_PLANTED = {
    "undefined": (CPP_UB_REPRO, "ubsan: "),
    "integer": ("""
#include <stdio.h>
int main(int argc, char**) {
    unsigned a = (unsigned)argc, b = a - 2;  // wraps around
    printf("%u\\n", b);
    return 0;
}
""", "ubsan: unsigned integer overflow"),
    "memory": ("""
#include <stdio.h>
#include <stdlib.h>
#include <string>
int main() {
    std::string s = std::to_string(12345) + "x";  // the C++ library is instrumented: no report
    if (s.size() != 6) return 1;
    int* p = (int*)malloc(4 * sizeof(int));
    p[0] = 1;
    if (p[2] > 7) printf("big\\n");
    free(p);
    return 0;
}
""", "use-of-uninitialized-value"),
    "thread": ("""
#include <thread>
int counter;
static void bump() { for (int i = 0; i < 1000; i++) counter++; }
int main() {
    std::thread a(bump), b(bump);
    a.join();
    b.join();
    return 0;
}
""", "data race"),
}

# reports as the sanitizers print them -> (kind, frames)
REPORTS = [
    ("""==7==ERROR: UndefinedBehaviorSanitizer: SEGV on unknown address 0x000000000000 (pc 0x55 bp 0x7f sp 0x7f T7)
==7==The signal is caused by a READ memory access.
    #0 0x55d0 in kv_dump /src/kv.c:77:37
    #1 0x55d1 in main /project/harness/stubs.cpp:35:18
""", "SEGV", ["kv_dump kv.c:77:37"]),
    ("""==7==WARNING: MemorySanitizer: use-of-uninitialized-value
    #0 0x55d0 in kv_dump /src/kv.c:77:37

  Uninitialized value was created by a heap deallocation
    #0 0x55d2 in free (/project/.stitch/build/repro+0x1)
""", "use-of-uninitialized-value", ["kv_dump kv.c:77:37"]),
    ("""==================
WARNING: ThreadSanitizer: data race (pid=9)
  Write of size 4 at 0x7b0400000010 by thread T1:
    #0 memcpy <null> (fuzzer+0xd3d3f) (BuildId: aa)
    #1 bump(int, char) /src/kv.c:12:3 (fuzzer+0x12) (BuildId: aa)

  Previous write of size 4 at 0x7b0400000010 by main thread:
    #0 other /src/kv.c:99:3 (fuzzer+0x12) (BuildId: aa)
""", "data race", ["bump kv.c:12:3"]),
]


class Fail(Exception):
    pass


def run_stitch(project: Path, *args, check=True, timeout=1800, use_json=True):
    cmd = [STITCH, "-C", str(project)] + (["--json"] if use_json else []) + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise Fail(f"stitch {' '.join(args)} exited {r.returncode}\nSTDOUT:\n{r.stdout[-2000:]}\nSTDERR:\n{r.stderr[-2000:]}")
    return r


def parse_json(r):
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        raise Fail(f"not JSON:\nSTDOUT:\n{r.stdout[-1000:]}\nSTDERR:\n{r.stderr[-1000:]}")


def set_sanitizers(toml_path: Path, name: str, sanitizers: list[str], lang: str):
    txt = toml_path.read_text()
    txt = re.sub(r'(?m)^name\s*=\s*"[^"]*"', f'name = "{name}"', txt)
    san_line = "sanitizers = [" + ", ".join(f'"{s}"' for s in sanitizers) + "]"
    if re.search(r"(?m)^sanitizers\s*=", txt):
        txt = re.sub(r"(?m)^sanitizers\s*=.*$", san_line, txt)
    elif "[build]" in txt:
        txt = txt.replace("[build]", f"[build]\n{san_line}", 1)
    elif lang == "rust" and "[rust]" in txt:
        txt = txt.replace("[rust]", f"[rust]\n{san_line}", 1)
    else:
        txt += f"\n[build]\n{san_line}\n"
    toml_path.write_text(txt)


def copy_demo(lang: str, dst: Path):
    src = ROOT / "examples" / f"{lang}-demo"
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".stitch"))


def cleanup_image(proj: Path):
    st = proj / ".stitch" / "state.json"
    if st.exists():
        try:
            img = json.loads(st.read_text()).get("image")
            if img:
                subprocess.run(["docker", "rmi", "-f", img], capture_output=True)
        except Exception:
            pass


def test_cpp_runtime_ubsan():
    """Compile and run runtime.cpp + stitch.h + stitch_standalone.h edge cases under Clang UBSan."""
    print("  cpp: runtime & standalone header UBSan unit tests", flush=True)
    img = stitch_docker.ensure_base("cpp", ("address", "undefined"))
    with tempfile.TemporaryDirectory(prefix="stitch-ubsan-rt-") as td:
        t = Path(td)
        (t / "test_rt.cpp").write_text(CPP_RUNTIME_UBSAN_TEST)
        (t / "test_sa.cpp").write_text(CPP_STANDALONE_UBSAN_TEST)
        shutil.copy2(ROOT / "languages" / "cpp" / "runtime" / "standalone" / "stitch_standalone.h", t / "stitch_standalone.h")
        script = (
            "set -eu\n"
            'FLAGS="$(/stitch/bin/stitch-flags --no-cov)"\n'
            'clang++ -std=c++17 $FLAGS -I/stitch/runtime/include /stitch/runtime/src/runtime.cpp /work/test_rt.cpp -o /tmp/test_rt\n'
            '/tmp/test_rt\n'
            'clang++ -std=c++17 $FLAGS -I/work /work/test_sa.cpp -o /tmp/test_sa\n'
            'UBSAN_OPTIONS=print_stacktrace=1:halt_on_error=1:abort_on_error=1 /tmp/test_sa\n'
        )
        r = subprocess.run(
            ["docker", "run", "--rm", "-v", f"{t}:/work:ro", img, "sh", "-c", script],
            capture_output=True, text=True, timeout=300,
        )
        if r.returncode != 0:
            raise Fail(f"runtime UBSan unit test failed (rc={r.returncode}):\n{r.stdout}\n{r.stderr}")


def test_clip_err():
    """Verify _clip_err keeps both sanitizer header and summary for long stderr."""
    head = "/stitch/runtime/src/runtime.cpp:1592:17: runtime error: null pointer passed as argument 2\n"
    middle = ("    #0 0x1234 in frame_placeholder /stitch/runtime/src/runtime.cpp:1592\n") * 80
    tail = "SUMMARY: UndefinedBehaviorSanitizer: undefined-behavior /stitch/runtime/src/runtime.cpp:1592:17"
    clipped = stitch_cli._clip_err(head + middle + tail)
    if "runtime error: null pointer" not in clipped or "SUMMARY: UndefinedBehaviorSanitizer" not in clipped:
        raise Fail(f"_clip_err dropped header or summary:\n{clipped}")
    if len(clipped) > 4100:
        raise Fail(f"_clip_err did not bound output length: {len(clipped)}")


def test_reports():
    """Reports of each sanitizer are recognized."""
    for text, kind, frames in REPORTS:
        rep = stitch_reports.parse_report(text, 134)
        if (rep["kind"], rep["frames"]) != (kind, frames):
            raise Fail(f"parse_report: expected {kind} {frames}, got {rep['kind']} {rep['frames']}")


def test_config_errors():
    """Sanitizers a language does not support are refused with a reason."""
    cases = [("cpp", ["ubsan"], '"undefined"'), ("cpp", ["address", "thread"], "cannot be combined"),
             ("cpp", ["leak"], "leaks are not checked"), ("cpp", ["undefned"], "did you mean"),
             ("objc", ["memory"], "not supported for objc"), ("rust", ["undefined"], "not supported for rust")]
    for lang, san, want in cases:
        err = stitch_sanitizers.error(lang, stitch_sanitizers.normalize(san)) or ""
        if want not in err:
            raise Fail(f"{lang} {san}: expected an error with {want!r}, got {err!r}")
    for lang in MATRIX:
        for san in MATRIX[lang] + [["address"]]:
            if stitch_sanitizers.error(lang, stitch_sanitizers.normalize(san)):
                raise Fail(f"{lang} {san} refused")


def test_reproducers(proj: Path, step):
    """`stitch repro` and `stitch report` build the library with the project's sanitizers too."""
    buckets = parse_json(run_stitch(proj, "crashes", "probe"))["buckets"]
    # the null pointer in kv_load, if the probe hit it: a report of the sanitizer (a failed check looks
    # the same in any build) that does not depend on what the heap holds, as the use after free does
    buckets.sort(key=lambda b: (b["kind"].startswith("check failed"), not any("kv_load" in f for f in b["frames"])))
    if not buckets:
        raise Fail("the probe found none of the planted bugs")
    bid = f"probe:{buckets[0]['id']}"
    step(f"repro & report ({buckets[0]['kind']})")
    out = proj / ".stitch" / "repro-test"
    run_stitch(proj, "repro", bid, "-o", str(out))
    verified = (out / "verified.txt").read_text()
    if not verified.startswith("verified"):
        raise Fail(f"repro {bid} not verified: {verified}")
    sa = proj / ".stitch" / "standalone" / "report-test"
    run_stitch(proj, "write", bid, "-o", str(sa))
    d = parse_json(run_stitch(proj, "report", str(sa / "repro.cpp"), "-o", str(proj / ".stitch" / "report-test"), check=False))
    if d.get("check", {}).get("status") != "same":
        raise Fail(f"report {bid}: {d.get('check')} {d.get('output', '')[-1500:]}")


def test_combo(lang: str, sanitizers: list[str], secs: int, check_diagnostics: bool):
    slug = "-".join(sanitizers) if sanitizers else "none"
    step = lambda s: print(f"  {lang} [{slug}]: {s}", flush=True)
    with tempfile.TemporaryDirectory(prefix=f"stitch-san-{lang}-{slug}-") as td:
        proj = Path(td) / f"{lang}-san-{slug}"
        copy_demo(lang, proj)
        set_sanitizers(proj / "stitch.toml", f"{lang}-san-{slug}", sanitizers, lang)
        try:
            step("build")
            run_stitch(proj, "build")

            step("check")
            d = parse_json(run_stitch(proj, "check"))
            if not d.get("ok") or not d.get("endpoints"):
                raise Fail(f"check failed: {d}")

            step("sample KvText & Pairs")
            for dt in ("KvText", "Pairs"):
                vals = parse_json(run_stitch(proj, "sample", dt, "-n", "10", "--seed", "1"))
                if not isinstance(vals, list) or len(vals) != 10:
                    raise Fail(f"sample {dt} returned unexpected result: {vals}")

            step(f"probe {secs}s")
            d = parse_json(run_stitch(proj, "probe", "--secs", str(secs), timeout=600))
            if not d.get("execs") or not d.get("edges_covered") or not d.get("corpus"):
                raise Fail(f"probe produced insufficient stats: {({k: d.get(k) for k in ('execs', 'edges_covered', 'corpus')})}")

            if lang == "cpp":
                step("write & try corpus program (standalone header)")
                corpus = sorted(
                    f for f in (proj / ".stitch" / "campaigns" / "probe").glob("w*/corpus/*")
                    if f.is_file() and not f.name.startswith(".")
                )
                if not corpus:
                    raise Fail("probe left no corpus programs")
                sa_out = proj / ".stitch" / "standalone" / "san-corpus"
                w = parse_json(run_stitch(proj, "write", str(corpus[0]), "-o", str(sa_out)))
                if w.get("check", {}).get("status") != "same":
                    raise Fail(f"standalone write fidelity failed: {w}")

                step("try planted bugs")
                src = proj / ".stitch" / "standalone" / "planted.cpp"
                src.parent.mkdir(parents=True, exist_ok=True)
                for code, kind in [CPP_PLANTED[s] for s in sanitizers if s in CPP_PLANTED] or [(CPP_UB_REPRO, "")]:
                    src.write_text(code)
                    r = parse_json(run_stitch(proj, "try", str(src), check=False))
                    if r.get("status") != "crash" or not r["report"]["kind"].startswith(kind):
                        raise Fail(f"planted bug: expected {kind or 'a crash'}, got: {r}")

                test_reproducers(proj, step)

                if check_diagnostics:
                    step("verify probe surfaces worker log on engine error")
                    r = run_stitch(proj, "probe", "nonexistent_endpoint_xyz", "--secs", "5",
                                   check=False, use_json=False)
                    if r.returncode == 0:
                        raise Fail("probe with nonexistent --only unexpectedly succeeded")
                    w0_log = proj / ".stitch" / "campaigns" / "probe" / "w0.log"
                    log_txt = w0_log.read_text(errors="replace") if w0_log.exists() else ""
                    if "matches no endpoint" not in log_txt:
                        raise Fail(f"w0.log did not capture parent error (log={log_txt!r})")
                    if "matches no endpoint" not in r.stderr:
                        raise Fail(f"stitch probe stderr did not surface w0.log error:\n{r.stderr}")
        finally:
            cleanup_image(proj)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("langs", nargs="*", help=" ".join(MATRIX))
    ap.add_argument("--only", help="one sanitizer combination, comma-separated")
    ap.add_argument("--secs", type=int, default=10, help="probe duration per sanitizer config")
    a = ap.parse_args()
    if set(a.langs) - set(MATRIX):
        ap.error(f"unknown language: {' '.join(set(a.langs) - set(MATRIX))}")

    only = None if a.only is None else list(stitch_sanitizers.normalize(a.only))

    test_clip_err()
    test_reports()
    test_config_errors()
    failed = []
    for lang in a.langs or MATRIX:
        print(f"{lang} sanitizers:", flush=True)
        try:
            if lang == "cpp":
                test_cpp_runtime_ubsan()
            for i, san in enumerate(MATRIX[lang] if only is None else [only]):
                test_combo(lang, san, a.secs, check_diagnostics=(lang == "cpp" and i == 0))
            print(f"  {lang} sanitizers: passed", flush=True)
        except (Fail, subprocess.TimeoutExpired) as e:
            print(f"  {lang} sanitizers: FAIL {e}", flush=True)
            failed.append(lang)
    if failed:
        sys.exit(f"failed: {' '.join(failed)}")
    print("all sanitizer combinations passed")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Runs this repository's pull-request checks on this PC, from the workflow files (docs/SPEC.md R184).

    python tools/local_ci.py [--ref REF] [--job NAME]... [--post] [--keep]
    python tools/local_ci.py --selftest

Local CI is the check that counts (the owner's standing rule): every step of every job that runs
on a pull request, on what GitHub tests (REF merged into origin/master), in a worktree under _local-ci/. The
steps come from .github/workflows/*.yml as they stand at that commit, so this copy cannot drift
from GitHub's: a `run:` step runs as written under Git Bash, and each action is replaced by its
local equivalent below. An action with no equivalent fails its step, so a new one must be given
one here before local CI passes again.

  checkout                 the worktree itself, at REF (default: the current branch's upstream)
  wrapper-validation       each gradle-wrapper.jar against the checksums of released Gradle versions
  setup-java / -android    JDK 21 and the Android SDK found on this PC
  setup-gradle             nothing: the local Gradle user home is the cache
  codeql-action init/analyze  the CodeQL CLI under tools/bin/codeql, same config file, same SARIF
  dependency-submission    nothing: the graph is computed by the review step
  dependency-review-action the PR's added or changed Gradle dependencies, asked of GitHub's
                           advisory database
  upload-artifact          copied under _local-ci/<sha>/artifacts; uploads only happen on GitHub

GitHub-only, not run here: uploading SARIF to code scanning, uploading artifacts, and the
Scorecard workflow (not a pull-request check). With --post, each job's result is posted to the
head commit as a commit status under the job's own check name (R155). GitHub requires every check
run and status of a required name to pass, so the status stands in only where GitHub ran no job of
that name; beside a failed GitHub run it cannot turn the check green.
Every step gets the time limit its workflow gives it; a step over its limit is killed with its
whole process tree and counts as failed.
"""

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
WINDOWS = os.name == "nt"
EXPR = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


# ---------------------------------------------------------------- workflow reading

def on_pull_request(doc):
    """True when the workflow runs on a pull request to master."""
    on = doc.get("on", doc.get(True))  # PyYAML reads a bare `on:` key as True
    if isinstance(on, str):
        return on == "pull_request"
    if isinstance(on, list):
        return "pull_request" in on
    if not isinstance(on, dict) or "pull_request" not in on:
        return False
    branches = (on.get("pull_request") or {}).get("branches")
    return not branches or "master" in branches


def expand_matrix(job):
    """One dict of matrix values per job instance: the axes' product, then `include` entries."""
    matrix = (job.get("strategy") or {}).get("matrix")
    if not matrix:
        return [{}]
    axes = {k: v for k, v in matrix.items() if k not in ("include", "exclude")}
    combos = [{}]
    for key, values in axes.items():
        combos = [dict(c, **{key: v}) for c in combos for v in values]
    combos = [c for c in combos if c] if axes else []
    for inc in matrix.get("include") or []:
        combos.append(dict(inc))
    return combos or [{}]


def evaluate(expr, ctx):
    """A workflow expression in the small subset these files use: literals, matrix.*, github.*,
    ==, !=, &&, ||, !, parentheses and the status functions. Anything else raises."""
    tokens = re.findall(r"'(?:[^']|'')*'|&&|\|\||==|!=|!|\(|\)|[A-Za-z_][\w.-]*\(\)|[A-Za-z_][\w.-]*|\d+(?:\.\d+)?", expr)
    if "".join(tokens) != re.sub(r"\s+", "", expr):
        raise ValueError("unsupported expression: %s" % expr)
    out = []
    for t in tokens:
        if t.startswith("'"):
            out.append(repr(t[1:-1].replace("''", "'")))
        elif t in ("&&", "||", "!"):
            out.append({"&&": " and ", "||": " or ", "!": " not "}[t])
        elif t in ("==", "!=", "(", ")"):
            out.append(t)
        elif t.endswith("()"):
            if t not in ("always()", "success()", "failure()", "cancelled()"):
                raise ValueError("unsupported function %s in %s" % (t, expr))
            out.append(repr({"always()": True, "success()": not ctx["failed"], "failure()": ctx["failed"], "cancelled()": False}[t]))
        elif t in ("true", "false", "null"):
            out.append({"true": "True", "false": "False", "null": "None"}[t])
        elif re.fullmatch(r"\d+(\.\d+)?", t):
            out.append(t)
        else:
            value = ctx["vars"]
            for part in t.split("."):
                if not isinstance(value, dict) or part not in value:
                    raise ValueError("unknown name %s in %s" % (t, expr))
                value = value[part]
            out.append(repr(value))
    # Safe to evaluate: every token above is an operator, a parenthesis or a repr() of a value, nothing else passes.
    return eval("".join(out), {"__builtins__": {}}, {})


def substitute(value, ctx):
    """${{ }} inside a string replaced by its value, recursively through lists and dicts."""
    if isinstance(value, str):
        whole = EXPR.fullmatch(value.strip())
        if whole:
            return evaluate(whole.group(1), ctx)
        return EXPR.sub(lambda m: str(evaluate(m.group(1), ctx)), value)
    if isinstance(value, list):
        return [substitute(v, ctx) for v in value]
    if isinstance(value, dict):
        return {k: substitute(v, ctx) for k, v in value.items()}
    return value


def step_runs(step, ctx):
    cond = step.get("if")
    if cond is None:
        return not ctx["failed"]
    text = str(cond).strip()
    m = EXPR.fullmatch(text)
    text = m.group(1) if m else text
    status_fn = re.search(r"\b(always|success|failure|cancelled)\(\)", text)
    ok = bool(evaluate(text, ctx))
    return ok if status_fn else ok and not ctx["failed"]


def jobs_of(src):
    """(workflow file, job id, job, matrix values, display name) for every pull-request job."""
    import yaml
    out, skipped = [], []
    for path in sorted(glob.glob(os.path.join(src, ".github", "workflows", "*.yml"))):
        with open(path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        wf = os.path.basename(path)
        for jid, job in (doc.get("jobs") or {}).items():
            if not on_pull_request(doc):
                skipped.append("%s %s: not a pull-request check" % (wf, job.get("name", jid)))
                continue
            for values in expand_matrix(job):
                ctx = {"vars": {"matrix": values, "github": github_context()}, "failed": False}
                out.append((wf, jid, job, values, substitute(job.get("name", jid), ctx)))
    return out, skipped


def github_context():
    return {"event_name": "pull_request", "ref": "refs/pull/local", "event": {"repository": {"private": False}}}


# ---------------------------------------------------------------- the machine

def git_bash():
    if not WINDOWS:
        return shutil.which("bash") or "/bin/bash"
    # git.exe sits in cmd\, mingw64\bin\ or ucrt64\bin\ of the install; bash.exe in its bin\.
    d = os.path.dirname(shutil.which("git") or r"C:\Program Files\Git\cmd\git.exe")
    for _ in range(3):
        bash = os.path.join(d, "bin", "bash.exe")
        if os.path.isfile(bash):
            return bash
        d = os.path.dirname(d)
    sys.exit("local_ci: Git Bash not found beside %s" % shutil.which("git"))


def find_jdk21():
    for home in [os.environ.get("JAVA_HOME_21_X64"), os.environ.get("JAVA_HOME")] + sorted(
            glob.glob(r"C:\Program Files\Eclipse Adoptium\jdk-21*"), reverse=True):
        if home and os.path.isfile(os.path.join(home, "release")):
            with open(os.path.join(home, "release"), encoding="utf-8", errors="replace") as f:
                if re.search(r'JAVA_VERSION="21\b', f.read()):
                    return home
    return None


def find_android_sdk():
    for home in [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk")]:
        if home and os.path.isdir(os.path.join(home, "platform-tools")):
            return home
    return None


def find_codeql():
    exe = "codeql.exe" if WINDOWS else "codeql"
    common = run_text(["git", "-C", ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir"]).strip()
    for base in [os.environ.get("CODEQL_DIST"), os.path.join(ROOT, "tools", "bin", "codeql"),
                 os.path.join(os.path.dirname(common), "tools", "bin", "codeql") if common else None]:
        if base and os.path.isfile(os.path.join(base, exe)):
            return os.path.normpath(os.path.join(base, exe))
    return None


def run_text(cmd, cwd=None, check=False):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError("%s failed: %s" % (" ".join(cmd), r.stderr.strip()))
    return r.stdout


def long_path(path):
    """Windows' long-path form, past the 260-character limit that test report and CodeQL cache paths exceed."""
    if WINDOWS and not path.startswith("\\\\?\\"):
        return "\\\\?\\" + os.path.abspath(path)
    return path


def remove_tree(path):
    """shutil.rmtree through Windows' long-path form (CodeQL's cache names pass 260 characters), also
    for read-only files, retried once after a pause for a process letting go; raises if it survives."""
    def writable(func, p, _):
        os.chmod(p, 0o700)
        func(p)
    path = long_path(path)
    for _ in range(2):
        if not os.path.exists(path):
            return
        try:
            shutil.rmtree(path, onerror=writable)
        except OSError:
            time.sleep(5)
    if os.path.exists(path):
        raise RuntimeError("could not remove %s" % path)


def kill_tree(proc):
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


def run_logged(cmd, cwd, env, log, minutes):
    """Runs cmd with its output appended to log; (exit code, timed out)."""
    with open(log, "ab") as out:
        out.write(("$ %s\n" % " ".join(cmd)).encode())
        out.flush()
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT)
        try:
            return proc.wait(timeout=minutes * 60), False
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            proc.wait()
            out.write(("\nlocal_ci: killed after %s minutes\n" % minutes).encode())
            return 124, True


# ---------------------------------------------------------------- one job

class Job:
    def __init__(self, runner, wf, jid, job, values, name):
        self.r, self.wf, self.job, self.name = runner, wf, job, name
        self.ctx = {"vars": {"matrix": values, "github": github_context()}, "failed": False}
        self.slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()
        self.logs = os.path.join(runner.work, "logs", self.slug)
        os.makedirs(self.logs, exist_ok=True)
        self.steps = []  # (name, outcome, seconds, note)
        self.codeql = None
        self.not_local = []

    def run(self):
        minutes = float(substitute(self.job.get("timeout-minutes", 360), self.ctx))
        deadline = time.time() + minutes * 60
        print("\n== %s (%s, limit %g min)" % (self.name, self.wf, minutes))
        # Each GitHub job starts from a fresh checkout: nothing one job built or wrote reaches the next.
        run_text(["git", "-C", self.r.src, "checkout", "-q", "-f", "--detach", self.r.tested], check=True)
        run_text(["git", "-C", self.r.src, "clean", "-q", "-ffdx"], check=True)
        for i, step in enumerate(self.job.get("steps") or [], 1):
            label = substitute(step.get("name") or step.get("uses") or step.get("run", "")[:40], self.ctx)
            if not step_runs(step, self.ctx):
                self.steps.append((label, "skipped", 0, ""))
                print("   - %-45s skipped" % label)
                continue
            left = (deadline - time.time()) / 60
            limit = min(float(substitute(step.get("timeout-minutes", left), self.ctx)), left)
            log = os.path.join(self.logs, "%02d-%s.log" % (i, re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-").lower()))
            start = time.time()
            try:
                if limit <= 0:
                    ok, note = False, "job time limit reached"
                elif "run" in step:
                    ok, note = self.run_step(substitute(step["run"], self.ctx), log, limit)
                else:
                    ok, note = self.use_step(step["uses"].split("@")[0], substitute(step.get("with") or {}, self.ctx), log, limit)
            except Exception as e:  # a step that cannot even start is a failed step, not a crash
                ok, note = False, "%s: %s" % (type(e).__name__, e)
            seconds = time.time() - start
            outcome = "passed" if ok else "FAILED"
            if ok is None:
                outcome, ok = "GitHub only", True
                self.not_local.append(label)
            self.steps.append((label, outcome, seconds, note))
            print("   - %-45s %-11s %6.0fs  %s" % (label, outcome, seconds, note))
            if not ok:
                self.ctx["failed"] = True
        return not self.ctx["failed"]

    def run_step(self, script, log, minutes):
        path = log[:-4] + ".sh"
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(script + "\n")
        cmd = [self.r.bash, "--noprofile", "--norc", "-eo", "pipefail", path]
        if self.codeql and self.codeql["mode"] == "manual":
            cmd = [self.r.codeql, "database", "trace-command", "--working-dir=" + self.r.src, self.codeql["db"], "--"] + cmd
        code, timed_out = run_logged(cmd, self.r.src, self.r.env, log, minutes)
        return code == 0, ("time limit %g min" % minutes if timed_out else "exit %d" % code)

    def use_step(self, action, with_, log, minutes):
        r = self.r
        if action == "actions/checkout":
            return True, "worktree at %s" % (r.sha[:12] if r.tested == r.sha else "%s merged into origin/master" % r.sha[:12])
        if action == "gradle/actions/wrapper-validation":
            return validate_wrapper(r.src)
        if action == "actions/setup-java":
            return (bool(r.env.get("JAVA_HOME")), "JDK 21 at %s" % r.env.get("JAVA_HOME"))
        if action == "android-actions/setup-android":
            return (bool(r.env.get("ANDROID_HOME")), "SDK at %s" % r.env.get("ANDROID_HOME"))
        if action in ("gradle/actions/setup-gradle", "gradle/actions/dependency-submission"):
            return True, "nothing to do locally"
        if action == "actions/upload-artifact":
            return None, keep_artifact(r, with_)
        if action == "github/codeql-action/init":
            return self.codeql_init(with_, log, minutes)
        if action == "github/codeql-action/analyze":
            return self.codeql_analyze(with_, log, minutes)
        if action == "actions/dependency-review-action":
            return dependency_review(r, log, minutes)
        if action == "ossf/scorecard-action" or action == "github/codeql-action/upload-sarif":
            return None, "GitHub only"
        return False, "no local equivalent for %s: add one to tools/local_ci.py" % action

    def codeql_init(self, with_, log, minutes):
        if not self.r.codeql:
            return False, "CodeQL CLI not found (tools/bin/codeql or CODEQL_DIST)"
        lang, mode = with_["languages"], with_.get("build-mode", "none")
        db = os.path.join(self.r.work, "codeql-db", lang)
        remove_tree(db)
        os.makedirs(os.path.dirname(db), exist_ok=True)
        cfg = os.path.normpath(os.path.join(self.r.src, with_["config-file"])) if with_.get("config-file") else None
        cmd = [self.r.codeql, "database", "init" if mode == "manual" else "create", db, "--language=" + lang,
               "--source-root=" + self.r.src, "--overwrite"]
        if mode != "manual":
            cmd.append("--build-mode=" + mode)
        if cfg:
            cmd.append("--codescanning-config=" + cfg)
        self.codeql = {"db": db, "mode": mode, "lang": lang}
        code, timed_out = run_logged(cmd, self.r.src, self.r.env, log, minutes)
        return code == 0, "%s database, build mode %s" % (lang, mode)

    def codeql_analyze(self, with_, log, minutes):
        if not self.codeql:
            return False, "analyze without init"
        db, lang = self.codeql["db"], self.codeql["lang"]
        start = time.time()
        if self.codeql["mode"] == "manual":
            code, _ = run_logged([self.r.codeql, "database", "finalize", db], self.r.src, self.r.env, log, minutes)
            if code != 0:
                return False, "finalize exit %d" % code
        out_dir = os.path.join(self.r.src, with_.get("output", "../results"))
        os.makedirs(out_dir, exist_ok=True)
        sarif = os.path.join(out_dir, lang + ".sarif")
        threads = max(1, (os.cpu_count() or 2) // 2)
        cmd = [self.r.codeql, "database", "analyze", db, "--format=sarif-latest", "--output=" + sarif,
               "--sarif-category=" + with_.get("category", "/language:" + lang), "--threads=%d" % threads]
        left = minutes - (time.time() - start) / 60
        code, timed_out = run_logged(cmd, self.r.src, self.r.env, log, left)
        self.codeql = None
        if code != 0:
            return False, "analyze exit %d" % code
        with open(sarif, encoding="utf-8") as f:
            doc = json.load(f)
        run0 = (doc.get("runs") or [{}])[0]
        rules = sum(len(c.get("rules") or []) for c in [run0.get("tool", {}).get("driver", {})] + run0.get("tool", {}).get("extensions", []))
        self.not_local.append("upload of the %s SARIF to code scanning" % lang)
        return True, "%d results, %d rules; upload is GitHub only" % (len(run0.get("results") or []), rules)


def fetch(url):
    with urllib.request.urlopen(url, timeout=60) as resp:
        return resp.read().decode().strip()


def validate_wrapper(src):
    """Every gradle-wrapper.jar must match the wrapper checksum of some released Gradle, as the action
    requires: a jar is often older than the distribution the properties name. Matches are remembered in
    _local-ci/wrapper-checksums.txt, so a known jar costs no request."""
    jars = glob.glob(os.path.join(src, "**", "gradle-wrapper.jar"), recursive=True)
    if not jars:
        return False, "no gradle-wrapper.jar"
    wanted = {}
    for jar in jars:
        with open(jar, "rb") as f:
            wanted.setdefault(hashlib.sha256(f.read()).hexdigest(), []).append(os.path.relpath(jar, src))
    known_file = os.path.join(ROOT, "_local-ci", "wrapper-checksums.txt")
    known = {}
    if os.path.isfile(known_file):
        with open(known_file, encoding="utf-8") as f:
            known = dict(line.split() for line in f if line.strip())
    missing = [s for s in wanted if s not in known]
    if missing:
        versions = json.loads(fetch("https://services.gradle.org/versions/all"))
        for v in versions:
            if not missing:
                break
            if v.get("snapshot") or v.get("nightly") or not v.get("wrapperChecksumUrl"):
                continue
            sha = fetch(v["wrapperChecksumUrl"])
            if sha in missing:
                known[sha] = v["version"]
                missing.remove(sha)
        os.makedirs(os.path.dirname(known_file), exist_ok=True)
        with open(known_file, "w", encoding="utf-8") as f:
            f.writelines("%s %s\n" % kv for kv in sorted(known.items()))
    if missing:
        return False, "no released Gradle has the wrapper checksum of %s" % ", ".join(p for s in missing for p in wanted[s])
    return True, "%d wrapper jar(s), each a released Gradle's (%s)" % (len(jars), ", ".join(sorted({known[s] for s in wanted})))


def keep_artifact(r, with_):
    dest = os.path.join(r.work, "artifacts", with_.get("name", "artifact"))
    kept = 0
    for pattern in str(with_.get("path", "")).split("\n"):
        pattern = pattern.strip()
        for p in glob.glob(os.path.join(r.src, pattern), recursive=True) if pattern else []:
            target = long_path(os.path.join(dest, os.path.relpath(p, r.src)))
            if os.path.isdir(long_path(p)):
                shutil.copytree(long_path(p), target, dirs_exist_ok=True)
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(long_path(p), target)
            kept += 1
    return "%d path(s) kept under artifacts/%s; the upload is GitHub only" % (kept, os.path.basename(dest))


# ---------------------------------------------------------------- dependency review

DEP_LINE = re.compile(r"[+\\]--- ([\w.-]+):([\w.-]+)(?::([^\s]+?))?(?: -> ([^\s]+))?(?: \([*cn]\))?$")


def gradle_deps(checkout, env, log, minutes):
    """{group:name: {versions}} over every configuration of :app, as Gradle resolves it."""
    code, _ = run_logged([os.path.join(checkout, "gradlew.bat" if WINDOWS else "gradlew"), "-q", ":app:dependencies"],
                         checkout, env, log + ".deps", minutes)
    if code != 0:
        raise RuntimeError("gradle dependencies exit %d in %s" % (code, checkout))
    found = {}
    with open(log + ".deps", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = DEP_LINE.search(line.rstrip())
            if m and (m.group(4) or m.group(3)):
                found.setdefault("%s:%s" % (m.group(1), m.group(2)), set()).add(m.group(4) or m.group(3))
    return found


def dependency_review(r, log, minutes):
    """The pull request's added or changed Gradle packages against GitHub's advisory database,
    failing on any advisory that affects the new version (dependency-review-action's default bar)."""
    run_text(["git", "-C", ROOT, "fetch", "-q", "origin", "master"])
    base = run_text(["git", "-C", ROOT, "merge-base", r.tested, "origin/master"], check=True).strip()
    base_dir = os.path.join(r.work, "base")
    if not os.path.isdir(base_dir):
        run_text(["git", "-C", ROOT, "worktree", "add", "--detach", base_dir, base], check=True)
    start = time.time()
    head = gradle_deps(r.src, r.env, log, minutes / 2)
    old = gradle_deps(base_dir, r.env, log + ".base", minutes / 2)
    changed = sorted("%s@%s" % (k, v) for k, vs in head.items() for v in vs if v not in old.get(k, ()))
    hits = []
    for i in range(0, len(changed), 50):
        args = ["gh", "api", "--paginate", "-X", "GET", "advisories", "-f", "ecosystem=maven", "-f", "per_page=100",
                "--jq", '.[] | "\\(.severity) \\(.ghsa_id) \\(.summary[:80])"']
        for pkg in changed[i:i + 50]:
            args += ["-f", "affects[]=" + pkg]
        hits += [line for line in run_text(args, check=True).splitlines() if line.strip()]
    with open(log, "a", encoding="utf-8") as f:
        f.write("base %s, %d packages changed:\n%s\nadvisories:\n%s\n" % (base, len(changed), "\n".join(changed), "\n".join(hits) or "none"))
    return not hits, "%d packages added or changed against %s, %d advisories (%.0fs)" % (
        len(changed), base[:12], len(hits), time.time() - start)


# ---------------------------------------------------------------- the run

class Runner:
    def __init__(self, args):
        run_text(["git", "-C", ROOT, "fetch", "-q", "origin"])
        ref = args.ref or run_text(["git", "-C", ROOT, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"]).strip()
        if not ref:
            sys.exit("local_ci: no --ref and the branch has no upstream; push it first")
        self.sha = run_text(["git", "-C", ROOT, "rev-parse", ref + "^{commit}"], check=True).strip()
        # Only code on one of this repository's own branches runs here, with this PC's credentials: never a fork's.
        if not run_text(["git", "-C", ROOT, "branch", "-r", "--contains", self.sha, "--list", "origin/*"]).strip():
            sys.exit("local_ci: %s is on no branch of origin; push it there first" % self.sha[:12])
        self.repo = run_text(["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], cwd=ROOT).strip()
        self.on_github = bool(self.repo) and bool(run_text(["gh", "api", "repos/%s/commits/%s" % (self.repo, self.sha), "--jq", ".sha"]).strip())
        self.tested = self.merge_commit(args.no_merge)
        self.work = os.path.join(ROOT, "_local-ci", self.sha[:12])
        self.src = os.path.join(self.work, "src")
        for wt in (self.src, os.path.join(self.work, "base")):
            if os.path.isdir(wt):
                run_text(["git", "-C", ROOT, "worktree", "remove", "--force", wt])
        remove_tree(self.work)
        os.makedirs(self.work)
        run_text(["git", "-C", ROOT, "worktree", "add", "--detach", self.src, self.tested], check=True)
        self.bash = git_bash()
        self.codeql = find_codeql()
        self.env = self.environment()

    def merge_commit(self, no_merge):
        """What GitHub tests on a pull request: REF merged into origin/master (refs/pull/N/merge), built here
        with merge-tree so no checkout moves. REF itself when it already contains master, or with --no-merge."""
        if no_merge or subprocess.run(["git", "-C", ROOT, "merge-base", "--is-ancestor", "origin/master", self.sha]).returncode == 0:
            return self.sha
        tree = subprocess.run(["git", "-C", ROOT, "merge-tree", "--write-tree", "origin/master", self.sha],
                              capture_output=True, text=True)
        if tree.returncode != 0:
            sys.exit("local_ci: %s does not merge cleanly into origin/master; rebase it first\n%s" % (self.sha[:12], tree.stdout))
        return run_text(["git", "-C", ROOT, "commit-tree", tree.stdout.split()[0], "-p", "origin/master", "-p", self.sha,
                         "-m", "local CI: merge %s into origin/master" % self.sha[:12]], check=True).strip()

    def environment(self):
        env = dict(os.environ)
        shim = os.path.join(self.work, "shim")
        os.makedirs(shim, exist_ok=True)
        with open(os.path.join(shim, "python3"), "w", encoding="utf-8", newline="\n") as f:
            f.write('#!/bin/sh\nexec "%s" "$@"\n' % sys.executable.replace("\\", "/"))
        jdk, sdk = find_jdk21(), find_android_sdk()
        path = [shim, os.path.dirname(sys.executable)] + ([os.path.join(jdk, "bin")] if jdk else [])
        env["PATH"] = os.pathsep.join(path + [env.get("PATH", "")])
        env.update(CI="true", GITHUB_ACTIONS="false", GITHUB_WORKSPACE=self.src, RUNNER_TEMP=os.path.join(self.work, "tmp"))
        os.makedirs(env["RUNNER_TEMP"], exist_ok=True)
        if jdk:
            env["JAVA_HOME"] = jdk
        else:
            env.pop("JAVA_HOME", None)
        if sdk:
            env["ANDROID_HOME"] = sdk
        # The CodeQL bundle's actions extractor runs its own PowerShell script, which a Restricted execution
        # policy refuses; this lets the processes started here run it, and changes no machine or user setting.
        if WINDOWS:
            env["PSExecutionPolicyPreference"] = "Bypass"
        return env

    def post(self, job, ok):
        local = "; GitHub only: " + ", ".join(job.not_local) if job.not_local else ""
        desc = ("Local CI passed" if ok else "Local CI failed") + local
        run_text(["gh", "api", "-X", "POST", "repos/%s/statuses/%s" % (self.repo, self.sha),
                  "-f", "state=" + ("success" if ok else "failure"), "-f", "context=" + job.name,
                  "-f", "description=" + desc[:140]], check=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ref", help="commit to check; default: the current branch's upstream")
    ap.add_argument("--job", action="append", help="run only the job with this check name (repeatable)")
    ap.add_argument("--post", action="store_true", help="post each job's result as a commit status")
    ap.add_argument("--keep", action="store_true", help="keep the worktrees afterwards")
    ap.add_argument("--no-merge", action="store_true", help="test REF itself, not REF merged into origin/master")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    r = Runner(a)
    print("local_ci: %s at %s%s%s" % (r.repo, r.sha, "" if r.on_github else " (NOT on GitHub)",
                                      "" if r.tested == r.sha else ", tested merged into origin/master as " + r.tested[:12]))
    print("  bash %s\n  JDK %s\n  SDK %s\n  CodeQL %s" % (r.bash, r.env.get("JAVA_HOME"), r.env.get("ANDROID_HOME"), r.codeql))
    if a.post and not r.on_github:
        sys.exit("local_ci: --post needs a commit GitHub has; push it first")
    jobs, skipped = jobs_of(r.src)
    results = []
    for wf, jid, job, values, name in jobs:
        if a.job and name not in a.job:
            continue
        j = Job(r, wf, jid, job, values, name)
        ok = j.run()
        results.append((j, ok))
        if a.post:
            r.post(j, ok)
    report = os.path.join(r.work, "report.md")
    with open(report, "w", encoding="utf-8") as f:
        f.write("# Local CI, %s\n\n| Check | Result | Steps not run locally |\n|---|---|---|\n" % r.sha)
        for j, ok in results:
            f.write("| %s | %s | %s |\n" % (j.name, "passed" if ok else "FAILED", ", ".join(j.not_local) or "none"))
        f.write("\nNot run here: %s\n" % ("; ".join(skipped) or "nothing"))
        for j, ok in results:
            f.write("\n## %s\n\n| Step | Outcome | Seconds | Note |\n|---|---|---|---|\n" % j.name)
            for label, outcome, seconds, note in j.steps:
                f.write("| %s | %s | %.0f | %s |\n" % (label, outcome, seconds, note.replace("|", "/")))
    print("\n" + "\n".join("%-28s %s" % (j.name, "passed" if ok else "FAILED") for j, ok in results))
    print("not run here: %s" % ("; ".join(skipped) or "nothing"))
    print("report: %s%s" % (report, "; statuses posted" if a.post else ""))
    if not a.keep:
        for wt in (r.src, os.path.join(r.work, "base")):
            if os.path.isdir(wt):
                run_text(["git", "-C", ROOT, "worktree", "remove", "--force", wt])
        remove_tree(os.path.join(r.work, "codeql-db"))
    return 0 if results and all(ok for _, ok in results) else 1


def selftest():
    ctx = {"vars": {"matrix": {"language": "python", "build-mode": "none", "timeout": 20}, "github": github_context()}, "failed": False}
    assert evaluate("matrix.build-mode == 'manual'", ctx) is False
    assert evaluate("matrix.build-mode != 'manual' && !(github.event_name == 'push')", ctx) is True
    assert substitute("Analyze (${{ matrix.language }})", ctx) == "Analyze (python)"
    assert substitute("${{ matrix.timeout }}", ctx) == 20
    assert substitute("${{ github.event.repository.private && 'never' || 'always' }}", ctx) == "always"
    assert step_runs({"if": "always()"}, dict(ctx, failed=True)) is True
    assert step_runs({"if": "matrix.language == 'python'"}, dict(ctx, failed=True)) is False
    assert step_runs({}, ctx) is True and step_runs({}, dict(ctx, failed=True)) is False
    for bad in ("secrets.TOKEN", "contains(matrix.language, 'p')", "matrix.language === 'x'"):
        try:
            evaluate(bad, ctx)
        except ValueError:
            continue
        raise AssertionError("accepted " + bad)
    job = {"strategy": {"matrix": {"include": [{"language": "a"}, {"language": "b"}]}}}
    assert expand_matrix(job) == [{"language": "a"}, {"language": "b"}]
    assert expand_matrix({"strategy": {"matrix": {"x": [1, 2], "y": ["p"]}}}) == [{"x": 1, "y": "p"}, {"x": 2, "y": "p"}]
    assert on_pull_request({True: {"pull_request": {"branches": ["master", "main"]}}})
    assert not on_pull_request({"on": {"push": {}, "schedule": []}})
    m = DEP_LINE.search("|    +--- androidx.room:room-runtime:2.8.4 -> 2.8.5 (*)")
    assert m and m.group(1, 2, 4) == ("androidx.room", "room-runtime", "2.8.5"), m
    m = DEP_LINE.search("\\--- org.robolectric:robolectric:4.17")
    assert m and m.group(3) == "4.17" and m.group(4) is None
    m = DEP_LINE.search("+--- androidx.compose.ui:ui-test-junit4 -> 1.12.1")
    assert m and m.group(3) is None and m.group(4) == "1.12.1", m
    print("local_ci selftest: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())

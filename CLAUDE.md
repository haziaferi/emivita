# Emivita — operating notes

`docs/SPEC.md` is the source of truth for this project (SPEC R149): one rule
per subject with a permanent number, the working agreements in its section 2
and the engineering rules in section 3. `docs/SPEC-history.md` has one line per
change. Sections not yet migrated stay in `docs/SPEC-legacy.md`, authoritative
until a pass moves them (R150). The old findings ledger is frozen evidence in
`docs/spec-evidence/findings-ledger.md`; a `§7 Rn` citation in the code means
its row n, and `docs/spec-evidence/identifier-map.md` resolves every other old
`§` citation. **This file carries commands, not reasoning** — where the two
ever disagree, SPEC.md wins and this file is the one that is wrong.

Changing the spec: follow the project-spec-writer skill (rewrite the rule,
add one history line, run its `speccheck`; new code cites `SPEC:Rnn`). A
finding is a rule change plus a history line, never a new ledger row (R150).

## Verifying a build (SPEC R153, ledger R57)

Three consecutive green builds were reported here over a compile that was
failing. Both signals agreed because they shared a cause.

```bash
rm -rf app/build/test-results
./gradlew assembleDebug testDebugUnitTest lintDebug > build.log 2>&1; echo "EXIT=$?"
grep -E "^e: |BUILD " build.log
ls -la app/build/test-results/testDebugUnitTest/*.xml | tail -3
```

Exit codes, stale `app/build/test-results` and reading the log: see Shared
Android/Gradle rules below.

R8 runs only on release, so the triad cannot see what it strips. Glance keys
placed widgets by class name and R8 merges the two widgets without the keep
in `proguard-rules.pro` (§7 R69); the gate reads the DEX, and CI runs it:

```bash
./gradlew :app:assembleRelease && python tools/r8_check.py
```

The repository is public and CI runs (§7 R86). `master` takes changes only
by pull request, merged when "Build, test, lint", "Release build, R8 gate",
"Analyze (java-kotlin)", "Analyze (python)", "Analyze (actions)" and "Dependency review"
are green: work on a branch, push it, open the PR, and let the owner merge.

Local CI is the check that counts (SPEC R184). `tools/local_ci.py` runs every
pull-request job from the workflow files on the pushed commit merged into
`origin/master`, in a worktree under `_local-ci/`, with a local stand-in for each
action (the CodeQL CLI lives in the main checkout's gitignored `tools/bin/codeql`).
`--post` puts each job's result on the commit under its check name. GitHub needs
every run and status of a required name to pass, so a local result stands in only
where GitHub ran no job of that name. About 45 minutes, 30 of them the traced
Kotlin build; it needs PyYAML, `gh`, JDK 21 and the Android SDK.

```bash
timeout 2h python tools/local_ci.py --post > local-ci.log 2>&1; echo "EXIT=$?"
```

How changes land (SPEC R155, R183): pick the merge method per PR. Squash by default for
feature and fix PRs (`gh pr merge N --squash`); rebase-merge (`--rebase`) when each
commit was deliberately kept clean and self-contained; a merge commit (`--merge`)
only for syncing branches, never for feature work.

Commits use this repository's local git
identity (`haziaferi`, the GitHub no-reply address); never put a personal
name, email or contact in a file or in commit metadata. Workflows are still
checked locally before a push (§7 R74): every `uses:` pinned to a commit SHA
that resolves to its `# vX` comment, every `with:` key an input of the
action's own `action.yml`, and actionlint (a binary under `tools/bin/`,
gitignored; fetch a release from rhysd/actionlint if it is missing).
`--resolve` needs the network.

```bash
python tools/workflow_check.py --resolve
```

`docs/purpose-map.md` is generated from `docs/purpose-map.json` (§7 R86):
edit the JSON and re-render. A new route, settings destination, activity,
widget, channel or top-level `*Dialog` / `*Sheet` / `*Card` composable fails
the check until it has a place on the map (or, for a card that is part of a
screen, in `parts`). CI runs `--check`.

```bash
python tools/purpose_map.py            # re-render, then check
python tools/purpose_map.py --check    # check only
```

The four palettes are derived, not typed (§7 R76): `tools/palette_derive.py`
prints `Color.kt`'s palette objects (`--kotlin`) and SPEC Appendix A
(`--tables`) from three agreed colours per register, and `--check` fails
when the appendix has drifted from the tool. Edit the seeds in the tool,
regenerate both, and let `PaletteSpecConsistencyTest` confirm the code.

```bash
python tools/palette_derive.py --check
```

Code health is computed, not eyeballed (§7 R82): `code_health.py --check` exits 1
on a comment block over three sentences, an import no longer used, or a
top-level declaration referenced only where it is declared. `--selftest` proves
each detector can still fire — run it before trusting a zero. `split_plan.py`
scores a proposed split of an oversized file (`--explain` the current one, then
`--solve` refines every seed); its cost counts boundary-crossing references,
`private` symbols that would need `internal`, lines over a 450-line cap, part
count and size spread.

```bash
python tools/code_health.py --selftest && python tools/code_health.py --check
python tools/code_health.py --graph app/src/main/java/.../Screen.kt /tmp/g.json
python tools/split_plan.py /tmp/g.json --solve
```

- `getValue`/`setValue` back every `var x by remember { … }` and are resolved by
  convention, never written out: `CONVENTION_IMPORTS` exempts them, and no
  textual census may call such an import unused. The compiler is the verifier.
- A `${…}` span inside a string is live Kotlin. Blanking it with the literal
  hides real references; `code_health.py`'s lexer reads comments and literals in
  one pass for that reason.

## On-device tests (§9 #20)

`app/src/androidTest/` runs against the real SQLCipher database, AlarmManager
and NotificationManager. It needs a **physical ARM device** attached — the
build ships no x86 libs, so no emulator and no CI job can run it.

```bash
adb devices
rm -rf app/build/outputs/androidTest-results
timeout 2h ./gradlew connectedDebugAndroidTest > device.log 2>&1; echo "EXIT=$?"
```

The time limits on the device commands here are **placeholders, not measured**: no run has a
recorded time (2027-01-01). Two hours is NeverTooManyBooks' slowest recorded suite, a larger one.
Write down the time of the next real run and set each limit to about three times it. `EXIT=124`
means the limit cut the run off: it failed. A cut-off run can leave the debug build installed and
its rows in the real database, without the clean-up a finished run does: check both before the
phone is used again, as the paragraphs below describe.

Results land in `app/build/outputs/androidTest-results/connected/`. Same
rules as for the build: clear the directory first, read the real exit code. The suite
installs a debug build over whatever is on the phone and writes (then deletes)
its own rows in the real database — check what is installed before running it
on a device that is not the test device.

`connectedDebugAndroidTest` **uninstalls the app when it finishes, and the
uninstall deletes its data** — every suite run from R59 to R75 wiped the
owner's phone (§7 R75). On a phone whose data matters, keep the APKs:

```bash
timeout 2h ./gradlew connectedDebugAndroidTest -Pandroid.injected.androidTest.leaveApksInstalledAfterRun=true > device.log 2>&1; echo "EXIT=$?"
```

To seed or clean a device pass without the suite's uninstall, install both
APKs and run the gated class directly (§7 R75). The test APK borrows the
Kotlin runtime from the app, which R8 renames in a release build, so this
only runs against a **debug** install — `adb install -r` the release back
afterwards; the data survives both (§7 R76).

```bash
./gradlew installDebug installDebugAndroidTest
timeout 30m adb shell am instrument -w -e class com.hazia.emivita.PassSeedTest -e seedPass true com.hazia.emivita.test/androidx.test.runner.AndroidJUnitRunner
```

Pseudolocale sweep (§7 R59) — every resource string renders accented, every
leftover literal renders plain English. The debug build has
`isPseudoLocalesEnabled = true`; the locale is set per app, not system-wide:

```bash
adb shell cmd locale set-app-locales com.hazia.emivita --locales en-XA   # or ar-XB, or it (§9 #28); "" to reset
adb shell uiautomator dump /sdcard/ui.xml && adb pull /sdcard/ui.xml      # the real accessibility tree
adb exec-out screencap -p > screen.png
```

en-XA glyph traps when matching text in a dump: b→ɓ, f→ƒ, v→V, x→Cyrillic х.
A dump does not surface `onClickLabel`; that half stays Robolectric-only.

The walk above is scripted (§7 R81): a route of string *keys* resolved through
`values-<lang>`, one screenshot and one dump per stop under `build/ui_walk/`,
and `--a11y` lists the nodes TalkBack has nothing to say about (labels are
matched by bounds, since uiautomator flattens Compose differently from
TalkBack; a control at the bottom edge is clipped and reads as unlabelled).
Needs the seed for the detail stops.

```bash
python tools/ui_walk.py --route all-screens --a11y            # --locale it|en-XA|"" first if needed
python tools/ui_walk.py --a11y build/ui_walk                  # the report alone, on saved dumps
```

## User-visible text (§9 #19)

Every string a user sees lives in `app/src/main/res/values/strings.xml`,
and every translation in `values-xx/strings.xml` is **complete or it does not
ship**: `TranslationCompletenessTest` fails on a missing or extra key, a
changed format argument, a plurals without one/other, or a value left in
English (its `identical` list is the record of deliberate same-word cases).
Italian needs `many` as well as `one`/`other` (CLDR 42). A new language is one
folder plus one entry in `AppLocale.SHIPPED`.
`HardcodedUiTextGateTest` fails the build on a literal handed to `Text()`,
`contentDescription`, a notification builder, or a `title`/`label` argument
in the UI layers. Its blind spot is a literal assigned to a `val` first;
en-XA on the device (`isPseudoLocalesEnabled`) is the complement.

- Composable: `stringResource(R.string.x)`. Callback or coroutine:
  `LocalResources.current.getString(...)` captured at composition — not
  `LocalContext`, which Compose lint rejects. Top-level `val` or enum:
  `@StringRes Int`, resolved at the render site.
- Deliberately not resources, do not "fix": `csvStatusLabel` (CSV is data),
  `MedPalette.displayName()` (Italian names, pinned to SPEC Appendix A), `CardLabels.ENGLISH`
  (test-pinned), `"Me"` (a stored sentinel), `MedicineIconOption.key`
  (persisted). Each says why at its declaration.
- `LiveControlBesideLabelGateTest` fails the build on a `Switch`, `Checkbox`
  or `RadioButton` that is its own tap target beside a label. Accepted
  shapes: the container carries the tap target (`toggleable`, `selectable`,
  or a `DropdownMenuItem` whose own `onClick` is the node) *and* the control
  is display-only (`onCheckedChange`/`onClick = null`); or the control names
  itself with a non-null `contentDescription`. Display-only alone no longer
  passes — deleting a row's modifier left an inert control and a green build
  until §7 R82.

A translation's *wording* is reviewed with `tools/strings_review.py` (§7 R81):
`--check` is deterministic (placeholders the test's regex misses, glyph
consistency, stale `identical` entries, `--` in comments) and exits 1;
`--sheet` writes every key by screen with EN beside IT and flags that aim the
reading (length ratio, Title Case, gendered forms, R67 glossary). The sheet
belongs in a scratch directory, not the repository.

```bash
python tools/strings_review.py --check
python tools/strings_review.py --sheet /tmp/it_sheet.md
```

## The reference app (§5, §7 R60, Appendix E)

medTimer v1.24.6 (MIT) is the reference. `docs/spec-evidence/appendix-e-medtimer-diff.md` is the
285-row code-level diff, with the ranked adoption list in E.4 and the
`import-as-is` candidates in E.1 — a copy needs `THIRD_PARTY_NOTICES.md`
with the MIT notice, created at the first copy. Thirty of medTimer's
scheduler tests run against Emivita's engine in
`app/src/test/.../core/scheduling/medtimer/`; when scheduling changes,
they say whether parity or a documented divergence moved.

Appendix F (`docs/spec-evidence/appendix-f-cross-app-diff.md`) is the same exercise against the rest of the field (HomeMedkit,
MediTrak, Did I Take My Meds?, Daily Pill, Pill Time, Dosage, the Medisafe /
MyTherapy listings) — **all GPL: ideas only, never code**. F.5 is the
re-ranked adoption list; §9 #24–#26 are the owner's picks from it. The
trees are under `Downloads/xapps/` beside `Downloads/medTimer-main/`.

## Editing files

- Line endings are enforced by `.gitattributes`; do not fight it. A text-mode
  rewrite once turned a three-line edit into a 990-line diff (§7 R57); the
  binary-mode rule is in the shared block below.
- XML comments: SPEC R154; the rule is in the shared block below.
- Prefer editing a file to regenerating it. Rewriting `Color.kt` wholesale is
  what silently dropped `NeutralMedicineAccent` and its 14 call sites; the
  palette objects are the one part of it the tool regenerates, and
  `NeutralMedicineAccent` sits below them for exactly that reason.

<!-- BEGIN shared:android-gradle-rules (generated from the owner's shared rules; edit the source, not this copy) -->
## Shared Android/Gradle rules

These hold in every Android/Gradle project here; the commands above say how they apply to this one.

- **Never put the build on the left of a pipe** when its exit code is what you are reading.
  `./gradlew … | tail` reports tail's status, and so does `$?` after it, and so does a background
  task's own "exit code 0". Redirect and print the code: `> build.log 2>&1; echo "EXIT=$?"`, then
  `grep` the log: "no visible errors" is not an assertion of success.
- **Clear `build/test-results` before quoting a test count**, and `build/outputs/androidTest-results`
  before an instrumented run. Both survive a failed compile, so parsing them hands back the previous
  run's numbers. Count from the XML, not Gradle's summary (a cached `UP-TO-DATE` test task reports a
  pass without running anything), and print the newest file's mtime beside the count.
- **Every `Test` task has a time limit**, about three times a normal full run
  (`tasks.withType<Test>().configureEach { timeout = Duration.ofMinutes(30) }`, with
  `import java.time.Duration` as the script's first line: written in full, `java` means the Java plugin's
  extension and fails; in a Groovy `build.gradle` it is `tasks.withType(Test).configureEach { … }`), and a
  wait inside a test has its own (`withTimeout` under `runBlocking`). Gradle sets
  none: on 2026-12-30 one hung test held a build lock for five hours. Device test tasks
  (`connected…`, managed-device `…AndroidTest`) are not `Test` tasks, so that line misses them: run
  the project's own device-test command (with the flags its section above gives) under the shell's
  `timeout`, about three times its normal run (Bash tool). A run the limit cuts off may leave the debug
  app and test APK installed and the suite's data on the device: check and restore them as that
  section says. Never clean up with `gradlew --stop`, `adb kill-server` or `adb reboot`: other
  sessions share the daemons of that Gradle version, the adb server and the phone.
- **Every 3 hours from its start, check whatever still runs**: whether its output and its processor time
  still move, and what it waits for. "Still running" is not an answer. Stop only a run you started, and find
  the cause before starting it again.
- **Lint demands real dashes, ellipses and `<plurals>`** the moment text lands in XML: write them that
  way first, with a quantity string at the call site rather than a formatted count. Fix what lint
  reports; do not baseline new findings.
- **XML comments never carry a double hyphen in the body.** Kotlin comments are unaffected.
- **A script that rewrites a file opens it in binary mode or passes `newline=""`.** Python's text mode
  on Windows rewrites every line ending, so a three-line edit becomes a whole-file diff.
- **Scripts with regexes, backslashes or non-ASCII go in a file** (write it with the editor tool, then
  run it), never into `python - <<'EOF'`: a doubled backslash arrives as one, and `\b` as 0x08.
<!-- END shared:android-gradle-rules -->

## Before saying something is done

- A claim about behaviour is either enforced by a test or labelled unverified
  (SPEC R164). `PaletteSpecConsistencyTest` is the pattern: it asserts the
  spec's own tables against what the app resolves.
- A finding changes the rule it concerns and adds one line to
  `docs/SPEC-history.md`; long evidence goes in its own file under
  `docs/spec-evidence/` (R150). No other new markdown file.
- The findings ledger is frozen at row 146: never add or edit a row.

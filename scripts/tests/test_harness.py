#!/usr/bin/env python3
"""Exercise selection and the real build script -> runner -> yugoc test boundary."""
import json
import os
from pathlib import Path
import pty
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from run_tests import default_yugoc, select_cases
from test_catalogue import ROOT, load_catalogue, members
from suite_paths import suite_index

YUGOC = default_yugoc(ROOT)
# Each yugoc run of a fixture plans it; the first compiles the fixture's planner.
COMMAND_DEADLINE_SECONDS = 60


class CompilerSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="skopjemu compiler selection ")
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def settings(self, text):
        (self.project / "yugo.local.toml").write_text(text)

    def test_live_is_default_even_when_a_snapshot_is_configured(self):
        with patch("toolchain.shutil.which", return_value="/live/yugoc"):
            self.assertEqual(default_yugoc(self.project), Path("/live/yugoc"))
            self.settings('[toolchain.skopjemu]\npath = "snapshot"\n')
            self.assertEqual(default_yugoc(self.project), Path("/live/yugoc"))

    def test_explicit_snapshot_mode_never_falls_back_to_path(self):
        with patch("toolchain.shutil.which", return_value="/live/yugoc"):
            self.settings('[options]\ntoolchain-mode = "snapshot"\n')
            self.assertIsNone(default_yugoc(self.project))
            self.settings('[options]\ntoolchain-mode = "snapshot"\n'
                          '[toolchain.skopjemu]\npath = "snapshot"\n')
            self.assertEqual(default_yugoc(self.project), self.project / "snapshot/bin/yugoc")

    def test_command_line_overrides_local_mode(self):
        self.settings('[options]\ntoolchain-mode = "snapshot"\n'
                      '[toolchain.skopjemu]\npath = "snapshot"\n')
        with patch("toolchain.shutil.which", return_value="/live/yugoc"):
            self.assertEqual(default_yugoc(self.project, ["toolchain-mode=live"]), Path("/live/yugoc"))
            self.settings('[options]\ntoolchain-mode = "live"\n'
                          '[toolchain.skopjemu]\npath = "snapshot"\n')
            self.assertEqual(default_yugoc(self.project), Path("/live/yugoc"))
            self.assertEqual(default_yugoc(self.project, ["toolchain-mode=snapshot"]),
                             self.project / "snapshot/bin/yugoc")

    def test_missing_live_compiler_and_invalid_mode_do_not_fall_back(self):
        self.settings('[toolchain.skopjemu]\npath = "snapshot"\n')
        with patch("toolchain.shutil.which", return_value=None):
            self.assertIsNone(default_yugoc(self.project))
        with self.assertRaisesRegex(ValueError, "snapshot or live"):
            default_yugoc(self.project, ["toolchain-mode=typo"])

    def test_nested_check_uses_the_builds_selected_compiler(self):
        with patch.dict(os.environ, {"SKOPJEMU_YUGOC": "/selected/yugoc"}):
            self.assertEqual(default_yugoc(self.project), Path("/selected/yugoc"))
            self.assertEqual(default_yugoc(), Path("/selected/yugoc"))


def case(name, suite="test_jit", architecture="x86"):
    return {"name": name, "labels": [suite, architecture]}


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.cases = [case("component.x86_jit.O0"), case("component.x86_jit.O2"),
                      case("component.jit_ir.O0", architecture="shared"),
                      case("component.powerpc_jit.O0", architecture="powerpc"),
                      case("jit_validation_api", architecture="shared"),
                      case("monitor", "test_session", "aarch64")]

    def test_architecture_includes_shared_without_other_guests(self):
        self.assertEqual(select_cases(self.cases, {"test_jit"}, "x86"),
                         [item["name"] for item in self.cases[:3]] + ["jit_validation_api"])

    def test_case_name_selects_both_optimization_levels(self):
        self.assertEqual(select_cases(self.cases, {"test_jit"}, patterns=["x86_jit"]),
                         ["component.x86_jit.O0", "component.x86_jit.O2"])

    def test_exact_leaf_and_overlapping_globs_do_not_duplicate(self):
        self.assertEqual(select_cases(self.cases, {"test_jit"},
                                      patterns=["component.x86_jit.O2", "x86_*"]),
                         ["component.x86_jit.O0", "component.x86_jit.O2"])

    def test_optimization_and_kind(self):
        self.assertEqual(select_cases(self.cases, {"test_jit"}, optimization=2, kind="components"),
                         ["component.x86_jit.O2"])
        self.assertEqual(select_cases(self.cases, {"test_jit"}, kind="checks"), ["jit_validation_api"])

    def test_cases_outside_the_suites_are_ignored(self):
        # Operating-system tests carry only the `os` label.
        cases = self.cases + [{"name": "linux_shell", "labels": ["os"]}]
        self.assertNotIn("linux_shell", select_cases(cases, {"test_jit", "test_session"}))

    def test_each_unmatched_filter_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "typo"):
            select_cases(self.cases, {"test_jit"}, patterns=["x86_*", "typo"])
        with self.assertRaisesRegex(ValueError, "no cases"):
            select_cases(self.cases, {"test_devices"})

    def test_catalogue_sources_exist_and_are_unique(self):
        catalogue = load_catalogue()
        sources = suite_index()
        for name, _, _ in members(catalogue, "components"):
            self.assertIn(name, sources)
        self.assertEqual(len(catalogue), 8)

    def test_build_module_is_not_a_suite(self):
        self.assertFalse(any(path.parent.name == "build" for path in suite_index().values()))

    def test_duplicate_membership_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "catalogue.json"
            path.write_text(json.dumps({"test_jit": {
                "description": "fixture", "components": {"x86": ["same", "same"]}, "checks": {},
            }}))
            with self.assertRaisesRegex(ValueError, "duplicate"):
                load_catalogue(path)

    def test_duplicate_json_key_cannot_drop_coverage(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "catalogue.json"
            path.write_text('{"test_jit": {}, "test_jit": {}}')
            with self.assertRaisesRegex(ValueError, "duplicate catalogue key"):
                load_catalogue(path)


def yugo_literal(value):
    """A Yugo string literal holding `value`, with character escapes."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


# The fixture registers four checks through the production catalogue reader and Python
# conventions (tests/build/catalogue.yugo and python.yugo, copied as its `harness`
# module). REGISTRATIONS marks where mutations add a registration.
ARGUMENT = 'a;b $c "d" ]=] ${libdir} {placeholder}\nsecond line'
SUCCESS = ("import os,sys; assert not os.isatty(0); "
           "assert os.environ['HARNESS_VALUE'] == 'with spaces'; "
           f"assert sys.argv[1] == {ARGUMENT!r}; print('PASS MARKER')")
REGISTRATIONS = "    // registrations\n"
FIXTURE_SCRIPT = f"""import build
import harness

func plan(_ b: inout build.Builder) {{
    let python = harness.python(&b)
    var cases = harness.load_catalogue(&b)
    b.defaults(build.test_defaults().serial())
    b.add_test(cases.check("pass_case").run(python.interpreter)
        .arg("-c")
        .arg({yugo_literal(SUCCESS)})
        .arg({yugo_literal(ARGUMENT)})
        .env("HARNESS_VALUE", "with spaces")
        .env("SECOND_VALUE", "two")
        .timeout(seconds: 10))
    b.add_test(cases.check("fail_case").run(python.interpreter)
        .arg("-c")
        .arg("import sys; print('FAIL MARKER'); sys.exit(3)")
        .timeout(seconds: 10))
    b.add_test(cases.check("skip_case").run(python.interpreter)
        .arg("-c")
        .arg("import sys; print('SKIP MARKER'); sys.exit(77)")
        .skip_exit(77)
        .timeout(seconds: 10))
    b.add_test(cases.check("timeout_case").run(python.interpreter)
        .arg("-c")
        .arg("import time; time.sleep(30)")
        .timeout(seconds: 1))
{REGISTRATIONS}    cases.finish(&b, optional: ["optional_case"])
}}
"""
CATALOGUE = {"test_host": {
    "description": "fixture host checks",
    "components": {},
    "checks": {"shared": ["pass_case", "fail_case", "skip_case", "timeout_case", "optional_case"]},
}}


def write_fixture(source, script=FIXTURE_SCRIPT, catalogue=None):
    (source / "tests/build").mkdir(parents=True)
    for module in ("catalogue.yugo", "python.yugo"):
        shutil.copy(ROOT / "tests/build" / module, source / "tests/build" / module)
    # A string is written as is, for malformed catalogues.
    text = catalogue if isinstance(catalogue, str) else json.dumps(catalogue or CATALOGUE, indent=2)
    (source / "tests/catalogue.json").write_text(text)
    (source / "yugo.toml").write_text('[package]\nname = "fixture"\nversion = "0.1.0"\n\n'
                                      '[build]\nscript = "build.yugo"\n'
                                      'script-modules = ["harness=tests/build"]\n')
    (source / "build.yugo").write_text(script)


@unittest.skipIf(YUGOC is None or not YUGOC.is_file(), "no selected yugoc")
class ToolchainPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="skopjemu toolchain plan ")
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        (self.source / "tools").mkdir()
        shutil.copy2(ROOT / "tests/build/compiler_tools.yugo", self.source / "tools/compiler_tools.yugo")
        (self.source / "yugo.toml").write_text(
            '[package]\nname = "toolchain_fixture"\nversion = "0.1.0"\n'
            '[build]\nscript = "build.yugo"\nscript-modules = ["tools=tools"]\n'
            '[toolchain.skopjemu]\noptional = true\n')
        (self.source / "main.yugo").write_text('func main() { print("toolchain fixture") }\n')
        (self.source / "probe.h").write_text('int probe(void);\n')
        (self.source / "build.yugo").write_text('''import build
import tools
func plan(_ b: inout build.Builder) {
    let selected = tools.compiler_tools(&b)
    var defaults = build.program_defaults()
    if !selected.is_live { defaults = defaults.compiler(selected.compiler) }
    b.defaults(defaults)
    let _ = b.add(build.program("probe", "main.yugo"))
    var bindings = build.bindings("bindings", header: "probe.h")
    if let generator = selected.bindgen { bindings = bindings.tool(generator) }
    let _ = b.add(bindings)
    let _ = b.add(build.command("identity", "python3")
        .arg("--compiler").input_arg(selected.compiler))
}
''')

    def plan(self, *arguments):
        return subprocess.run([str(YUGOC), "build", "--plan", *arguments], cwd=self.source,
                              text=True, capture_output=True, timeout=COMMAND_DEADLINE_SECONDS)

    def test_default_and_explicit_live_use_invoking_tools_and_track_runtime_inputs(self):
        for options in ((), ("--option", "toolchain-mode=live")):
            with self.subTest(options=options):
                result = self.plan(*options)
                self.assertEqual(result.returncode, 0, result.stderr)
                actions = {action["name"]: action for action in json.loads(result.stdout)["actions"]}
                self.assertEqual(actions["probe"]["arguments"][0], str(YUGOC))
                self.assertTrue(any(Path(path).name == "libyugo_runtime.a" for path in actions["probe"]["inputs"]))
                self.assertEqual(actions["bindings"]["arguments"][1], str(YUGOC.with_name("yugo-bindgen")))
                self.assertIn("{yugoc}", actions["identity"]["inputs"])
                self.assertNotIn("{toolchain:", result.stdout)

    def test_explicit_snapshot_mode_requires_a_snapshot(self):
        result = self.plan("--option", "toolchain-mode=snapshot")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no Yugo snapshot", result.stderr)

    def test_local_snapshot_selection_and_command_line_live_override(self):
        (self.source / "yugo.local.toml").write_text('[options]\ntoolchain-mode = "snapshot"\n')
        result = self.plan()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no Yugo snapshot", result.stderr)
        live_result = self.plan("--option", "toolchain-mode=live")
        self.assertEqual(live_result.returncode, 0, live_result.stderr)

    def test_unknown_mode_is_rejected(self):
        result = self.plan("--option", "toolchain-mode=typo")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("toolchain-mode", result.stderr)


@unittest.skipIf(YUGOC is None or not YUGOC.is_file(), "no selected yugoc")
class ExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="skopjemu harness ")
        cls.source = Path(cls.temporary.name) / "source $literal"
        write_fixture(cls.source)
        cls.runner = ROOT / "scripts/tests/run_tests.py"

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def run_runner(self, *arguments, project=None, stdin=subprocess.DEVNULL):
        return subprocess.run([sys.executable, str(self.runner), "--project", str(project or self.source),
                               "--yugoc", str(YUGOC), *arguments],
                              stdin=stdin, capture_output=True, text=True,
                              timeout=COMMAND_DEADLINE_SECONDS)

    def run_case(self, name, *extra):
        return self.run_runner("test_host", "--case", name, *extra)

    def test_explicit_python_interpreter(self):
        result = subprocess.run([str(YUGOC), "build", "--plan", "--option",
                                 f"python={sys.executable}"], cwd=self.source,
                                text=True, capture_output=True, timeout=COMMAND_DEADLINE_SECONDS)
        self.assertEqual(result.returncode, 0, result.stderr)
        tests = json.loads(result.stdout)["tests"]
        self.assertTrue(tests)
        self.assertTrue(all(test["arguments"][0] == sys.executable for test in tests))

    def test_planned_commands_and_properties(self):
        planned = subprocess.run([str(YUGOC), "build", "--plan"], cwd=self.source, text=True,
                                 capture_output=True, timeout=COMMAND_DEADLINE_SECONDS)
        self.assertEqual(planned.returncode, 0, planned.stderr)
        tests = {test["name"]: test for test in json.loads(planned.stdout)["tests"]}
        passing = tests["pass_case"]
        self.assertTrue(passing["arguments"][0].endswith("python3") or "python" in passing["arguments"][0])
        self.assertEqual(passing["arguments"][-1], ARGUMENT)
        self.assertTrue(passing["serial"])
        self.assertEqual(passing["timeout-ms"], 10000)
        self.assertEqual(passing["labels"], ["test_host", "shared"])
        self.assertEqual(passing["environment"], {"HARNESS_VALUE": "with spaces", "SECOND_VALUE": "two"})
        self.assertNotIn("optional_case", tests)

    def test_success_and_environment(self):
        result = self.run_case("pass_case")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("pass_case: passed", result.stdout)

    def test_callers_terminal_is_not_inherited_by_cases(self):
        master, slave = pty.openpty()
        try:
            result = self.run_runner("test_host", "--case", "pass_case", stdin=slave)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        finally:
            os.close(slave)
            os.close(master)

    def test_failure_propagates_with_case_output(self):
        result = self.run_case("fail_case")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL MARKER", result.stdout + result.stderr)

    def test_skip_is_reported(self):
        result = self.run_case("skip_case")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("skip_case: skipped", result.stdout)

    def test_timeout_is_enforced(self):
        result = self.run_case("timeout_case")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("timeout_case: failed", result.stdout)

    def test_whole_suite_through_yugoc_reports_each_case(self):
        result = subprocess.run([str(YUGOC), "test", "test_host"], cwd=self.source,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=COMMAND_DEADLINE_SECONDS)
        self.assertNotEqual(result.returncode, 0)
        for line in ("pass_case: passed", "fail_case: failed", "skip_case: skipped",
                     "timeout_case: failed"):
            self.assertIn(line, result.stdout)
        self.assertIn("FAIL MARKER", result.stdout + result.stderr)

    def test_list_never_executes(self):
        result = self.run_case("fail_case", "--list")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "fail_case")

    def test_unknown_suite_and_case_do_not_pass(self):
        result = self.run_case("unknown")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("matched nothing", result.stderr)
        result = self.run_runner("test_typo", "--list-suites")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown suites", result.stderr)

    def test_missing_project_does_not_pass(self):
        result = self.run_runner("test_host", "--list", project=self.source / "absent")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot read the catalogue", result.stderr)

    def test_registration_errors_stop_planning(self):
        mutations = (
            ('    b.add_test(cases.check("unknown_case").run("true"))\n', None,
             "Add unknown_case to tests/catalogue.json"),
            ('    b.add_test(cases.check("pass_case").run("true"))\n', None,
             "Duplicate test case: pass_case"),
            ("", {"test_host": {**CATALOGUE["test_host"], "checks": {
                "shared": CATALOGUE["test_host"]["checks"]["shared"] + ["missing_case"]}}},
             "Catalogue case missing_case was not registered"),
            ("", {"test_host": {**CATALOGUE["test_host"], "checks": {"guest": ["pass_case"]}}},
             "unknown architecture"),
            # A trailing comma: the build's reader is strict JSON, like json.loads.
            ("", '{"test_host": {"description": "x", "components": {}, '
                 '"checks": {"shared": ["pass_case",]}}}',
             "tests/catalogue.json, byte"),
        )
        for registration, catalogue, diagnostic in mutations:
            with self.subTest(diagnostic=diagnostic), tempfile.TemporaryDirectory() as temporary:
                source = Path(temporary) / "source"
                script = FIXTURE_SCRIPT.replace(REGISTRATIONS, REGISTRATIONS + registration)
                write_fixture(source, script, catalogue)
                result = subprocess.run([str(YUGOC), "test", "--list"], cwd=source, text=True,
                                        capture_output=True, timeout=COMMAND_DEADLINE_SECONDS)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(diagnostic, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

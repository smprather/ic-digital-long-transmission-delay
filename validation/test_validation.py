import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(
    os.environ.get("RCREDUCE_BINARY", ROOT / "target/debug/spice-subckt-rc-reduce")
).resolve()
TWO_PORT = """\
.subckt cell a b
R1 a x 0.01
R2 x b 0.01
C1 x 0 1p
.ends cell
"""


@unittest.skipUnless(shutil.which("ngspice"), "requires ngspice")
class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.directory = Path(self.tempdir.name)

    def write(self, name, content):
        path = self.directory / name
        path.write_text(content, encoding="utf-8")
        return path

    def run_validation(self, script, *arguments):
        self.assertTrue(BINARY.is_file(), f"build reducer first: {BINARY}")
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "validation" / script),
                "--binary",
                str(BINARY),
                *arguments,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_charge_check_compares_excess_charge_in_conductive_network(self):
        source = self.write("source.spice", TWO_PORT)
        changed = self.write(
            "changed.spice",
            """\
.subckt cell a b
R1 a b 0.02
C1 a 0 0.5p
C2 b 0 0.5p
.ends cell
""",
        )
        result = self.run_validation(
            "charge-conservation.py", str(source), "--compare", str(changed)
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("FAIL", result.stdout)
        self.assertIn("1.00e+00", result.stdout)

    def test_admittance_checks_off_diagonal_dynamic_current(self):
        source = self.write("source.spice", TWO_PORT)
        changed = self.write(
            "changed.spice",
            """\
.subckt cell a b
R1 a b 0.02
C1 a 0 0.25p
C2 b 0 0.25p
.ends cell
""",
        )
        result = self.run_validation(
            "port-response.py",
            str(source),
            "--compare",
            str(changed),
            "--start-hz",
            "1e6",
            "--stop-hz",
            "1e6",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("AC minus DC", result.stdout)
        self.assertRegex(result.stdout, r"(a <- b|b <- a)")

    def test_invalid_cell_after_valid_cell_is_an_error(self):
        source = self.write("source.spice", TWO_PORT)
        empty = self.write("empty.spice", "* no subcircuit\n")
        result = self.run_validation("charge-conservation.py", str(source), str(empty))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("empty.spice", result.stderr)

    def test_unknown_wrapper_requires_an_explicit_model(self):
        source = self.write(
            "source.spice",
            ".subckt cell a b c d\nX1 a b c d custom_mos\nC1 a b 1p\n.ends cell\n",
        )
        rejected = self.run_validation("port-response.py", str(source))
        self.assertEqual(rejected.returncode, 1, rejected.stdout)
        self.assertIn("custom_mos", rejected.stderr)
        accepted = self.run_validation(
            "port-response.py", str(source), "--fet-model", "custom_mos"
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)

    def test_tau_sweep_selects_a_smaller_compliant_reduction(self):
        source = self.write(
            "source.spice",
            """\
.subckt cell a b
R1 a x 100
C1 x b 1f
.ends cell
""",
        )
        output = self.directory / "selected"
        result = self.run_validation(
            "port-response.py",
            str(source),
            "--tau-candidates",
            "0,1e-12,1e-10",
            "--start-hz",
            "1e5",
            "--stop-hz",
            "1e7",
            "--output-dir",
            str(output),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("selected tau=1e-12", result.stdout)
        self.assertNotIn("R1", (output / source.name).read_text(encoding="utf-8"))

    @unittest.skipUnless(os.name == "posix", "requires Unix file permissions")
    def test_selected_output_preserves_existing_permissions(self):
        source = self.write("source.spice", TWO_PORT)
        directory = self.directory / "selected"
        directory.mkdir()
        destination = directory / source.name
        destination.write_text("* old output\n", encoding="utf-8")
        destination.chmod(0o644)
        result = self.run_validation(
            "port-response.py", str(source), "--output-dir", str(directory)
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(".SUBCKT cell", destination.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o644)

    @unittest.skipUnless(os.name == "posix", "requires Unix links and pipes")
    def test_selected_output_refuses_links_and_special_files(self):
        source = self.write("source.spice", TWO_PORT)
        other = self.write("other.spice", "* unrelated file\n")
        directory = self.directory / "selected"
        directory.mkdir()
        destination = directory / source.name
        for kind, create, message in (
            ("symlink", lambda: destination.symlink_to(other), "regular file"),
            ("hard link", lambda: os.link(source, destination), "overwrite an input"),
            ("pipe", lambda: os.mkfifo(destination), "regular file"),
        ):
            with self.subTest(kind=kind):
                create()
                try:
                    result = self.run_validation(
                        "port-response.py", str(source), "--output-dir", str(directory)
                    )
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(message, result.stderr)
                finally:
                    destination.unlink()
        self.assertEqual(source.read_text(encoding="utf-8"), TWO_PORT)
        self.assertEqual(other.read_text(encoding="utf-8"), "* unrelated file\n")

    def test_validation_reduces_with_the_mos_instances_still_present(self):
        source = self.write(
            "source.spice",
            """\
.subckt cell d g s vss
M1 d g s tap nmos
R1 vss tap 1
C1 tap g 1f
.ends cell
""",
        )
        output = self.directory / "selected"
        result = self.run_validation(
            "port-response.py",
            str(source),
            "--output-dir",
            str(output),
            "--flag=--short-body-to-rail",
            "--start-hz",
            "1e6",
            "--stop-hz",
            "2e6",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "M1 d g s vss nmos", (output / source.name).read_text(encoding="utf-8")
        )

    def test_port_check_accepts_retargeted_device_taps_with_zero_volt_aliases(self):
        source = self.write(
            "source.spice",
            ".subckt cell d g s vss\nM1 tap g s vss nmos\nR1 d tap 1\nC1 d g 1p\n.ends cell\n",
        )
        candidate = self.write(
            "candidate.spice",
            ".subckt cell d g s vss\nM1 d g s vss nmos\nValias d tap 0\nC1 d g 1p\n.ends cell\n",
        )
        result = self.run_validation(
            "port-response.py", str(source), "--compare", str(candidate)
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.run_validation(
            "port-response.py",
            str(source),
            "--compare",
            str(candidate),
            "--device-terminals",
        )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("signal terminal changed", result.stderr)

    def test_full_order_passive_projection_matches_mesh_admittance(self):
        result = self.run_validation(
            "passive-macromodel.py",
            "--rows",
            "2",
            "--columns",
            "3",
            "--order",
            "8",
            "--start-hz",
            "1e6",
            "--stop-hz",
            "1e8",
            "--relative-error-limit",
            "1e-7",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PRIMA-style", result.stdout)


if __name__ == "__main__":
    unittest.main()

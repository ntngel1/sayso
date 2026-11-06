import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from mandate import weakening

SPEC = "app/test/RefundSpec.scala"
BASE = '''class RefundSpec extends BaseSpec {
  "Возврат" should {
    "S-1 отдаёт 200" in {
      status shouldBe 200
    }
    "S-2 отказ без права" in {
      status shouldBe 403
    }
    "S-3 повтор" in {
      repeat shouldBe Conflict
    }
    "S-4 ждёт развилку" in pending
  }
}
'''


class WeakeningTests(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.git("init", "-q")
        self.write("spec/config.yaml", "test_index: scalatest\n")
        self.write(SPEC, BASE)
        self.write("app/Refund.scala", "object Refund\n")
        self.base = self.commit()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True).stdout

    def write(self, path, text):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "next")
        return self.git("rev-parse", "HEAD").strip()

    def run_weakening(self, *flags):
        with contextlib.chdir(self.root), contextlib.redirect_stdout(io.StringIO()) as out:
            code = weakening.main(["--base", self.base, *flags])
        self.assertEqual(code, 0)
        return out.getvalue()

    def findings(self):
        return {item["file"]: item for item in json.loads(self.run_weakening("--json"))["items"]}

    def test_removed_test_file_is_reported_as_removed_file_only(self):
        self.write("app/test/OtherSpec.scala", '"x" should {\n  "y" in {\n    a shouldBe 1\n  }\n}\n')
        self.base = self.commit()
        (self.root / "app/test/OtherSpec.scala").unlink()
        self.commit()

        self.assertEqual(self.findings()["app/test/OtherSpec.scala"]["findings"], [{"kind": "removed-file"}])

    def test_test_gone_from_head_is_reported_by_full_name_with_its_assert(self):
        self.write(SPEC, BASE.replace('    "S-3 повтор" in {\n      repeat shouldBe Conflict\n    }\n', ""))
        self.commit()

        self.assertEqual(self.findings()[SPEC]["findings"], [
            {"kind": "removed-test", "name": "Возврат / S-3 повтор"},
            {"kind": "removed-assert", "line": 10, "text": "repeat shouldBe Conflict"}])

    def test_test_turned_ignored_or_pending_is_disabled_and_already_pending_one_is_not(self):
        self.write(SPEC, BASE.replace('"S-1 отдаёт 200" in {', '"S-1 отдаёт 200" ignore {')
                   .replace("      status shouldBe 403\n", "      pending\n      status shouldBe 403\n"))
        self.commit()

        self.assertEqual(self.findings()[SPEC]["findings"], [
            {"kind": "disabled", "name": "Возврат / S-1 отдаёт 200", "line": 3},
            {"kind": "disabled", "name": "Возврат / S-2 отказ без права", "line": 6}])

    def test_removed_asserts_are_capped_at_five_per_file_and_moved_ones_are_not_counted(self):
        asserts = "".join(f"      field{n} shouldBe {n}\n" for n in range(7))
        self.write(SPEC, BASE.replace("      status shouldBe 200\n", "      status shouldBe 200\n" + asserts))
        self.base = self.commit()
        self.write(SPEC, BASE.replace("      status shouldBe 200\n", "").replace("      repeat shouldBe Conflict\n",
                                                                          "      repeat shouldBe Conflict\n      status shouldBe 200\n"))
        self.commit()

        item = self.findings()[SPEC]
        self.assertEqual([finding["text"] for finding in item["findings"]], [f"field{n} shouldBe {n}" for n in range(5)])
        self.assertEqual(item["more"], 2)
        self.assertIn("и ещё удалённых ассертов: 2", self.run_weakening())

    def test_added_tests_and_code_changes_mean_no_weakening(self):
        self.write(SPEC, BASE.replace('    "S-4', '    "S-5 новый" in {\n      ok shouldBe true\n    }\n    "S-4'))
        self.write("app/Refund.scala", "object Refund { val x = 1 }\n")
        self.commit()

        self.assertEqual(self.run_weakening(), "Ослаблений нет\n")

    def test_json_goes_to_stdout_and_out_file_alike_with_head_and_base(self):
        self.write(SPEC, BASE.replace("      status shouldBe 403\n", ""))
        head = self.commit()
        out = self.root / "local/weakening.json"

        printed = json.loads(self.run_weakening("--json", "--out", str(out)))
        text = self.run_weakening()

        self.assertEqual(printed, json.loads(out.read_text()))
        self.assertEqual((printed["head"], printed["base"]), (head, self.base))
        self.assertEqual(text, f"{SPEC}\n  удалён ассерт, строка 7: status shouldBe 403\n")


if __name__ == "__main__":
    unittest.main()

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from mandate import triage


class TriageTests(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.results = Path(directory.name) / "mutations.json"
        self.results.write_text(json.dumps({"head": "abc", "dirty": False, "items": [
            {"id": "m1", "claim": "Сценарии S-1", "status": "killed"},
            {"id": "m2", "claim": "Сценарии S-2", "status": "survived"},
            {"id": "m3", "claim": "Сценарии S-3", "status": "broken"}]}, ensure_ascii=False))

    def triage(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = triage.main(["--results", str(self.results), *args])
        return code, out.getvalue() + err.getvalue()

    def items(self):
        return {item["id"]: item for item in json.loads(self.results.read_text())["items"]}

    def test_class_and_why_are_written_into_the_result_in_place(self):
        code, _ = self.triage("m2", "equivalent", "--why", "порядок проверок не влияет на ответ")

        data = json.loads(self.results.read_text())
        self.assertEqual(code, 0)
        self.assertEqual((data["head"], self.items()["m2"]["class"], self.items()["m2"]["why"]),
                         ("abc", "equivalent", "порядок проверок не влияет на ответ"))

    def test_equivalent_and_diagnostic_need_why_and_leave_the_file_untouched(self):
        before = self.results.read_text()

        codes = [self.triage("m2", cls)[0] for cls in ("equivalent", "diagnostic")]

        self.assertEqual(codes, [2, 2])
        self.assertEqual(before, self.results.read_text())
        self.assertEqual(self.triage("m3", "runner")[0], 0)

    def test_killed_mutation_gets_no_class(self):
        code, output = self.triage("m1", "real")

        self.assertEqual(code, 2)
        self.assertIn("поймана", output)

    def test_list_prints_survivors_with_class_and_why_or_without_class(self):
        self.triage("m2", "diagnostic", "--why", "исход только в логе")

        code, output = self.triage("--list")

        self.assertEqual(code, 0)
        self.assertEqual(output.splitlines(), ["m2  survived  диагностическая: исход только в логе — Сценарии S-2",
                                               "m3  broken  без класса — Сценарии S-3"])


if __name__ == "__main__":
    unittest.main()

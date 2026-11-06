import contextlib
import io
from pathlib import Path
import tempfile
import unittest

import yaml

from mandate import mutations, mutations_plan

SERVICE = "app/services/OrderService.scala"


def entry(scenario, commits, old="if (params.skip) {", new="if (false) {", test="controllers.CancelSpec: S-1 name"):
    return {"scenario": scenario, "commits": commits,
            "mutation": {"file": SERVICE, "old": old, "new": new, "module": "front-api", "tests": [test]}}


class MutationsPlanTests(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        (self.root / "app/services").mkdir(parents=True)
        (self.root / SERVICE).write_text("    if (params.skip) {\n      done\n    }\n    status == Paid\n    status == Paid\n")

    def tearDown(self):
        self.directory.cleanup()

    def test_same_mutation_of_different_scenarios_merges_claims_and_suites(self):
        journal = [entry("S-1", ["abc1234"], test="controllers.CancelSpec: S-1 отмена"),
                   entry("S-2", ["abc1234"], test="controllers.CancelSpec: S-2 повтор"),
                   entry("S-3", ["abc1234"], test="controllers.RefundSpec: S-3 возврат")]

        plan, invalid = mutations_plan.build(journal)

        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["claims"], ["S-1", "S-2", "S-3"])
        self.assertEqual(plan[0]["tests"], ["controllers.CancelSpec", "controllers.RefundSpec"])
        self.assertEqual(invalid, [])

    def test_from_of_journal_mutation_is_carried_into_the_plan(self):
        journal = [entry("S-1", ["abc"]), entry("S-2", ["abc"], old="status == Paid")]
        journal[0]["mutation"]["from"] = "then"

        plan, _ = mutations_plan.build(journal)

        self.assertEqual([mutation.get("from") for mutation in plan], ["then", None])

    def test_commits_filter_keeps_entries_sharing_a_commit_by_prefix(self):
        journal = [entry("S-1", ["abc1234"], old="a"), entry("S-2", ["def5678ff"], old="b"),
                   {"scenario": "S-3", "commits": ["abc1234"]}]

        plan, _ = mutations_plan.build(journal, ["def5678ff00", "999"])

        self.assertEqual([mutation["claims"] for mutation in plan], [["S-2"]])

    def test_constant_condition_is_rewritten_to_negation(self):
        plan, _ = mutations_plan.build([entry("S-1", ["abc"], new="if (true) {")])

        self.assertEqual(plan[0]["new"], "if (!(params.skip)) {")
        self.assertEqual(plan[0]["rewritten"], "constant condition")

    def test_old_must_occur_exactly_once_in_repo(self):
        journal = [entry("S-1", ["abc"]), entry("S-2", ["abc"], old="status == Paid", new="status != Paid"),
                   entry("S-3", ["abc"], old="status == Refunded", new="true")]

        plan, invalid = mutations_plan.build(journal, repo=self.root)

        self.assertEqual([mutation["claims"] for mutation in plan], [["S-1"]])
        self.assertEqual([(mutation["claims"], mutation["invalid"]) for mutation in invalid],
                         [(["S-2"], "old ambiguous (2)"), (["S-3"], "old not found")])

    def test_command_writes_runnable_plan_and_lists_invalid(self):
        journal = self.root / "journal.yaml"
        journal.write_text(yaml.safe_dump([entry("S-1", ["abc"]), entry("S-2", ["abc"], old="status == Paid", new="false")],
                                          allow_unicode=True))
        out = self.root / "plan.json"
        stdout = io.StringIO()

        with contextlib.redirect_stdout(stdout):
            code = mutations_plan.main(["--journal", str(journal), "--out", str(out), "--repo", str(self.root)])

        self.assertEqual(code, 1)
        self.assertEqual([mutation["id"] for mutation in mutations.load(out)], ["m1"])
        self.assertIn("S-2: old ambiguous (2)", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()

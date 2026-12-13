"""Tests for the BudgetRail command-line interface."""

from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from budgetrail.cli import default_database_path, main
from budgetrail.storage import BudgetStore


class CliTests(TestCase):
    """Verify the public command-line behavior."""

    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory()
        self.store = BudgetStore(Path(self.temporary_directory.name) / "test.db")
        self.store.initialize()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_status_reports_no_active_budget(self) -> None:
        """Status without an ID should explain what the user needs to provide."""
        output = StringIO()
        with redirect_stdout(output):
            exit_code = main(["status"], store=self.store)

        self.assertEqual(exit_code, 0)
        self.assertIn("Provide a budget ID", output.getvalue())

    def test_no_command_displays_help(self) -> None:
        """Running without a command should display useful help."""
        output = StringIO()
        with redirect_stdout(output):
            exit_code = main([], store=self.store)

        self.assertEqual(exit_code, 0)
        self.assertIn("Control budgets for AI coding agents", output.getvalue())

    def test_data_directory_can_be_isolated_for_packaged_runtime(self) -> None:
        with mock.patch.dict("os.environ", {"BUDGETRAIL_DATA_DIR": "/tmp/budgetrail-test"}):
            self.assertEqual(
                default_database_path(),
                Path("/tmp/budgetrail-test/budgetrail.db"),
            )

    def test_create_and_status_commands_use_persistent_budget(self) -> None:
        create_output = StringIO()
        with redirect_stdout(create_output):
            exit_code = main(
                ["create", "--task", "Implement login", "--limit", "10"],
                store=self.store,
            )

        self.assertEqual(exit_code, 0)
        budget_id = create_output.getvalue().splitlines()[0].removeprefix("Budget created: ")

        status_output = StringIO()
        with redirect_stdout(status_output):
            exit_code = main(["status", budget_id], store=self.store)

        self.assertEqual(exit_code, 0)
        self.assertIn("Task: Implement login", status_output.getvalue())
        self.assertIn("Remaining: $10.00", status_output.getvalue())

    def test_spend_command_updates_budget(self) -> None:
        created = self.store.create("Implement login", Decimal("10"))
        output = StringIO()

        with redirect_stdout(output):
            exit_code = main(
                ["spend", created.id, "--amount", "2.25"],
                store=self.store,
            )

        self.assertEqual(exit_code, 0)
        self.assertIn("Remaining: $7.75", output.getvalue())

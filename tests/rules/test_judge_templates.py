"""Rules for judge templates: a custom template does not keep the old model-graded layout."""

from pathlib import Path

from inspect_evals_lint.rules.judge_templates import judge_template_legacy_layout
from tests.conftest import context_for, write


def _run(tmp_path: Path, source: str):
    package = tmp_path / "my_eval"
    write(package / "__init__.py", "")
    write(package / "scorer.py", source)
    return list(judge_template_legacy_layout(context_for(package)))


def _diagnostics(results):
    return [r for r in results if hasattr(r, "status") and hasattr(r, "message")]


class TestTemplateArgument:
    def test_begin_data_literal_warns(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import model_graded_qa

JUDGE = model_graded_qa(template="Question: {question}\\n[BEGIN DATA]\\n{answer}\\n[END DATA]")
""",
        )
        (d,) = _diagnostics(results)
        assert d.status == "warn"
        assert "model_graded_qa()" in d.message
        assert "[BEGIN DATA]" in d.message

    def test_module_constant_resolves(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import model_graded_fact

TEMPLATE = "Grade this.\\n***\\n{question}\\n***\\n{answer}"
scorer = model_graded_fact(template=TEMPLATE)
""",
        )
        (d,) = _diagnostics(results)
        assert d.status == "warn"

    def test_default_template_passes(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import model_graded_qa

scorer = model_graded_qa()
""",
        )
        assert [r.status for r in results] == ["pass"]

    def test_custom_template_without_markers_passes(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import model_graded_qa

scorer = model_graded_qa(template="Question: {question}\\nAnswer: {answer}\\nVerdict:")
""",
        )
        assert [r.status for r in results] == ["pass"]

    def test_hardened_nonce_template_passes(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.scorer import model_graded_qa

scorer = model_graded_qa(
    template="[BEGIN QUESTION ({grader_nonce})]\\n{question}\\n[END QUESTION ({grader_nonce})]"
)
""",
        )
        assert [r.status for r in results] == ["pass"]


class TestHandFormattedPrompt:
    def test_f_string_with_end_data_in_scorer_warns(self, tmp_path):
        results = _run(
            tmp_path,
            """
from inspect_ai.model import get_model
from inspect_ai.scorer import INCORRECT, Score, scorer

@scorer(metrics=[])
def graded():
    async def score(state, target):
        prompt = f"Question: {state.input}\\n[BEGIN DATA]\\n{state.output.completion}\\n[END DATA]"
        reply = await get_model(role="grader").generate(prompt)
        return Score(value=INCORRECT)
    return score
""",
        )
        (d,) = _diagnostics(results)
        assert d.status == "warn"
        assert "grader prompt" in d.message

    def test_markers_in_an_unused_string_pass(self, tmp_path):
        results = _run(
            tmp_path,
            """
NOTE = "the model splits fields with [BEGIN DATA] in its own output"
""",
        )
        assert [r.status for r in results] == ["pass"]

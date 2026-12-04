from pathlib import Path

from nsoh.input_broker import run_interactive_python


def test_input_request_resumes_same_process(tmp_path):
    answers = []
    result = run_interactive_python(
        "name = input('Product name? ')\nprint('created:' + name)",
        tmp_path, ask=lambda prompt, options: answers.append(prompt) or "CHIMERA",
    )
    assert result.returncode == 0
    assert result.input_count == 1
    assert answers == ["Product name? "]
    assert "created:CHIMERA" in result.output


def test_multiple_inputs_resume_in_order(tmp_path):
    prompts = iter(["first?", "second?"])
    result = run_interactive_python(
        "a = input('first?')\nb = input('second?')\nprint(a + ':' + b)",
        tmp_path, ask=lambda prompt, options: next(prompts) + "-value",
    )
    assert result.returncode == 0
    assert result.input_count == 2
    assert "first?-value:second?-value" in result.output


def test_sensitive_prompt_is_user_only(tmp_path):
    class NeverCallModel:
        def chat(self, *args, **kwargs):
            raise AssertionError("model must not see password prompts")

    seen = []
    result = run_interactive_python(
        "secret = input('Password: ')\nprint('received')",
        tmp_path, ask=lambda prompt, options: seen.append(prompt) or "human-secret",
        llm=NeverCallModel(),
    )
    assert result.returncode == 0
    assert seen == ["Password: "]
    assert "received" in result.output


def test_missing_user_channel_fails_closed(tmp_path):
    result = run_interactive_python("input('Need value: ')", tmp_path)
    assert result.returncode == 125
    assert "no interactive user channel" in result.output


def test_noninteractive_program_runs_normally(tmp_path):
    result = run_interactive_python("print('hello')", tmp_path)
    assert result.returncode == 0
    assert "hello" in result.output


def test_python_exception_is_reported(tmp_path):
    result = run_interactive_python("raise ValueError('broken')", tmp_path)
    assert result.returncode != 0
    assert "ValueError: broken" in result.output


def test_agent_can_answer_unambiguous_prompt(tmp_path):
    class AnsweringModel:
        def chat(self, *args, **kwargs):
            class Result:
                ok = True
                data = {"action": "answer", "value": "CHIMERA", "reason": "explicit task context"}
                text = ""
            return Result()

    def must_not_ask(prompt, options):
        raise AssertionError("agent had enough context to answer")

    result = run_interactive_python(
        "name = input('Product name? ')\nprint('created:' + name)",
        tmp_path, ask=must_not_ask, llm=AnsweringModel(),
        task="Create a product named CHIMERA.",
    )
    assert result.returncode == 0
    assert "created:CHIMERA" in result.output


def test_getpass_is_brokered_without_sending_secret_to_model(tmp_path):
    class NeverCallModel:
        def chat(self, *args, **kwargs):
            raise AssertionError("secret input must never be sent to the model")

    seen = []
    result = run_interactive_python(
        "import getpass\nvalue = getpass.getpass('Password: ')\nprint('accepted')",
        tmp_path, ask=lambda prompt, options: seen.append(prompt) or "secret-value",
        llm=NeverCallModel(),
    )
    assert result.returncode == 0
    assert seen == ["Password: "]
    assert "secret-value" not in result.output
    assert "accepted" in result.output


def test_empty_string_is_a_valid_input(tmp_path):
    result = run_interactive_python(
        "value = input('Optional value: ')\nprint(repr(value))",
        tmp_path, ask=lambda prompt, options: "",
    )
    assert result.returncode == 0
    assert "''" in result.output

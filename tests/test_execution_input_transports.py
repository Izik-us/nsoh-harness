import shlex
import sys

from nsoh.core.input_broker import InputBroker, run_interactive_python
from nsoh.utilities.shell import run_shell


def test_shared_broker_uses_agent_only_for_unambiguous_answers():
    class Model:
        def __init__(self, action):
            self.action = action
            self.calls = 0

        def chat(self, *args, **kwargs):
            self.calls += 1
            class Result:
                ok = True
                data = self.action
                text = ""
            return Result()

    model = Model({"action": "answer", "value": "CHIMERA", "reason": "task explicitly names it"})
    asked = []
    broker = InputBroker(ask=lambda prompt, options: asked.append(prompt) or "human", llm=model,
                         task="Create a product named CHIMERA.", code="input('Product name?')")
    assert broker.resolve("Product name?") == "CHIMERA"
    assert not asked and model.calls == 1


def test_shared_broker_never_sends_secret_prompt_to_model():
    class Model:
        def chat(self, *args, **kwargs):
            raise AssertionError("secret prompt reached model")

    asked = []
    broker = InputBroker(ask=lambda prompt, options: asked.append(prompt) or "human-secret", llm=Model())
    assert broker.resolve("API key: ") == "human-secret"
    assert asked == ["API key: "]


def test_python_runner_resumes_process_with_shared_broker(tmp_path):
    broker = InputBroker(ask=lambda prompt, options: "Bells", task="Ask for the university name.")
    result = run_interactive_python("name = input('University? ')\nprint('VALUE=' + name)", tmp_path,
                                    broker=broker)
    assert result.returncode == 0
    assert result.input_count == 1
    assert "VALUE=Bells" in result.output


def test_shell_runner_brokers_a_flushed_runtime_prompt(tmp_path):
    source = 'import sys; print("Enter product name: ", end="", flush=True); value = input(); print("VALUE=" + value)'
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(source)}"
    prompts = []
    result = run_shell(command, tmp_path, timeout=10,
                       input_handler=lambda prompt: prompts.append(prompt) or "CHIMERA")
    assert result.rc == 0, result.output
    assert prompts == ["Enter product name:"]
    assert "VALUE=CHIMERA" in result.output


def test_shell_runner_fails_closed_when_input_is_cancelled(tmp_path):
    source = 'import sys; print("Enter product name: ", end="", flush=True); input()'
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(source)}"
    result = run_shell(command, tmp_path, timeout=10, input_handler=lambda _prompt: None)
    assert result.rc != 0
    assert "input cancelled" in result.output.lower()


def test_model_context_redacts_embedded_credentials():
    captured = []

    class Model:
        def chat(self, messages, **kwargs):
            captured.extend(messages)
            class Result:
                ok = True
                data = {"action": "answer", "value": "CHIMERA", "reason": "task"}
                text = ""
            return Result()

    broker = InputBroker(
        llm=Model(), task="Create CHIMERA",
        code="API_KEY='sk-abcdefghijklmnop123456'\nPASSWORD=supersecret",
    )
    assert broker.resolve("Product name?") == "CHIMERA"
    model_text = "\n".join(message["content"] for message in captured)
    assert "supersecret" not in model_text
    assert "sk-abcdefghijklmnop123456" not in model_text
    assert "<redacted>" in model_text


def test_confirmation_prompt_is_always_human_only():
    class Model:
        def chat(self, *args, **kwargs):
            raise AssertionError("confirmation prompt reached model")

    asked = []
    broker = InputBroker(ask=lambda prompt, options: asked.append(prompt) or "no", llm=Model())
    assert broker.resolve("Do you want to continue? [y/N]") == "no"
    assert asked == ["Do you want to continue? [y/N]"]

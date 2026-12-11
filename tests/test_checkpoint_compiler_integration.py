"""Opt-in integration with the native schema-v2 recipes shell compiler.

Set AMPLIFIER_RECIPES_SOURCE to a recipes checkout and, if needed,
AMPLIFIER_RECIPES_PYTHON to an interpreter with that checkout's parser
dependencies. No package is installed and no shared sys.path is modified:
only the compiler subprocess gets the explicit source PYTHONPATH. Its import
origins, dependency versions and exact compiled commands are retained in JUnit
properties.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


RECIPE = Path(__file__).parent.parent / "recipes" / "single-task-pipeline.yaml"
TASK_IDS = {
    "ordinary": ("task-1", "task-1"),
    "quotes": ("can't \"double-quote\"", "can't \"double-quote\""),
    "backslashes": (r"path\to\task\n", r"path\to\task\n"),
    "normalization": (" \tfirst\nsecond\n \t", "firstsecond"),
    "unicode": ("tâche-世界-🚀", "tâche-世界-🚀"),
    "empty": ("", ""),
    "shell-text": (
        "$(touch shell-sentinel); `touch shell-sentinel` $HOME",
        "$(touch shell-sentinel); `touch shell-sentinel` $HOME",
    ),
    "python-text": (
        "' + str(__import__('pathlib').Path('python-sentinel').touch()) + '",
        "' + str(__import__('pathlib').Path('python-sentinel').touch()) + '",
    ),
    "taskid-delimiter": (
        "first\nTASKID_DELIM\ntouch taskid-sentinel\nlast",
        "firstTASKID_DELIMtouch taskid-sentinellast",
    ),
    "python-delimiter": (
        "first\nPYTHON\ntouch python-sentinel\nlast",
        "firstPYTHONtouch python-sentinellast",
    ),
    "both-delimiters": (
        " \t'\"\\世界\nTASKID_DELIM\ntouch taskid-sentinel\n"
        "PYTHON\ntouch python-sentinel\n__AMP_HDOC_0__\n"
        "$(touch substitution-sentinel)\n \t",
        "'\"\\世界TASKID_DELIMtouch taskid-sentinel"
        "PYTHONtouch python-sentinel__AMP_HDOC_0__"
        "$(touch substitution-sentinel)",
    ),
    "inline-delimiters": (
        "prefix-TASKID_DELIM-PYTHON-'\"\\-世界",
        "prefix-TASKID_DELIM-PYTHON-'\"\\-世界",
    ),
    "quotes-backslashes-unicode": (
        " \tcan't \"quote\"\\task\\n-世界-🚀\n ",
        "can't \"quote\"\\task\\n-世界-🚀",
    ),
}

COMPILER_SCRIPT = r"""
import hashlib
import json
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import amplifier_recipe_runner
from amplifier_recipe_runner import engine
from amplifier_recipe_runner import _shell_source
from amplifier_recipe_runner._shell_source import compiler, heredoc, profile

root = Path(sys.argv[1]).resolve()
package = root / "src" / "amplifier_recipe_runner"
profile.require_parser_profile()

def source_origins():
    origins = {}
    for name, module in tuple(sys.modules.items()):
        if name == "amplifier_recipe_runner" or name.startswith("amplifier_recipe_runner."):
            path = Path(module.__file__).resolve()
            assert path.is_relative_to(package), (name, str(path), str(package))
            origins[name] = {
                "path": str(path),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
    return origins

before = source_origins()
request = json.load(sys.stdin)
commands = {
    case: {
        step: engine._substitute_shell_variables(template, {"current_task": {"task_id": task}})
        for step, template in request["templates"].items()
    }
    for case, task in request["task_ids"].items()
}
origins = source_origins()
for name, entry in before.items():
    assert origins[name] == entry, (name, "source changed during compilation")
print(json.dumps({
    "commands": commands,
    "evidence": {
        "recipes_head": subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip(),
        "runner_version": amplifier_recipe_runner.__version__,
        "python": sys.version,
        "executable": sys.executable,
        "dependencies": {
            name: metadata.version(name)
            for name in ("tree-sitter", "tree-sitter-bash", "PyYAML")
        },
        "origins": origins,
    },
}))
"""


@pytest.fixture(scope="module")
def compiled_commands(tmp_path_factory, record_testsuite_property):
    source = os.environ.get("AMPLIFIER_RECIPES_SOURCE")
    if not source:
        pytest.skip("Set AMPLIFIER_RECIPES_SOURCE for the opt-in compiler integration")
    root = Path(source).resolve(strict=True)
    assert (root / "src/amplifier_recipe_runner/_shell_source/heredoc.py").is_file()
    interpreter = os.environ.get("AMPLIFIER_RECIPES_PYTHON", sys.executable)
    recipe = yaml.safe_load(RECIPE.read_text(encoding="utf-8"))
    templates = {
        step["id"]: step["command"]
        for step in recipe["steps"]
        if step["id"] in {"check-checkpoint", "write-checkpoint"}
    }
    assert set(templates) == {"check-checkpoint", "write-checkpoint"}
    env = os.environ.copy()
    env.update(
        PYTHONPATH=str(root / "src"),
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    result = subprocess.run(
        [interpreter, "-B", "-P", "-s", "-c", COMPILER_SCRIPT, str(root)],
        input=json.dumps({
            "templates": templates,
            "task_ids": {case: task for case, (task, _) in TASK_IDS.items()},
        }),
        cwd=tmp_path_factory.mktemp("checkpoint-compiler"),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    compiled = json.loads(result.stdout)
    record_testsuite_property("checkpoint_compiler", json.dumps(compiled["evidence"]))
    record_testsuite_property(
        "checkpoint_compiled_commands", json.dumps(compiled["commands"])
    )
    for case, commands in compiled["commands"].items():
        task_id, _ = TASK_IDS[case]
        for command in commands.values():
            opener = re.match(r"TASK_ID=\$\(cat <<'([^']+)'", command)
            assert opener is not None
            delimiter = opener.group(1)
            assert delimiter not in task_id.split("\n")
            assert f"\n{delimiter}\n" in command
            if "TASKID_DELIM" in task_id.split("\n"):
                assert delimiter != "TASKID_DELIM"
    return compiled["commands"]


@pytest.mark.parametrize("case", TASK_IDS)
@pytest.mark.parametrize(
    "initial", ["missing", "empty", "existing", "missing-list", "already-completed"]
)
def test_compiled_checkpoint_round_trip(tmp_path, compiled_commands, case, initial):
    """Compile real command bodies, execute Bash, and inspect exact disk effects."""
    _, expected_id = TASK_IDS[case]
    commands = compiled_commands[case]
    checkpoint = tmp_path / ".superpowers-checkpoint.json"
    data = {
        "completed_tasks": [expected_id] if initial == "already-completed" else [],
        "metadata": {"keep": "世界"},
    }
    if initial == "existing":
        data["completed_tasks"] = ["earlier-task"]
    elif initial == "missing-list":
        del data["completed_tasks"]
    elif initial == "missing":
        data = {}
    if initial != "missing":
        checkpoint.write_text(json.dumps(data), encoding="utf-8")
    original = checkpoint.read_bytes() if checkpoint.exists() else None

    def run(step):
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", commands[step]],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        return result.stdout

    expected_check = "true\n" if initial == "already-completed" else "false\n"
    assert run("check-checkpoint") == expected_check
    assert (checkpoint.read_bytes() if checkpoint.exists() else None) == original
    assert {path.name for path in tmp_path.iterdir()} == (
        set() if initial == "missing" else {checkpoint.name}
    )

    message = f"Checkpoint saved: {expected_id}\n"
    assert run("write-checkpoint") == message
    if initial != "already-completed":
        data.setdefault("completed_tasks", []).append(expected_id)
    assert json.loads(checkpoint.read_text(encoding="utf-8")) == data
    saved = checkpoint.read_bytes()
    assert run("check-checkpoint") == "true\n"
    assert checkpoint.read_bytes() == saved
    assert run("write-checkpoint") == message
    assert checkpoint.read_bytes() == saved
    assert {path.name for path in tmp_path.iterdir()} == {checkpoint.name}
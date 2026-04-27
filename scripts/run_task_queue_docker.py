#!/usr/bin/env python3
"""
Run PinchBench tasks through a bounded Docker queue.

Each task runs in its own container. At most --concurrency containers are
running at once, each task writes results to the mounted host pb-results tree,
and finished containers are removed after docker logs/inspect are saved.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_RESULTS_ROOT = REPO_ROOT / "pb-results"
DEFAULT_IMAGE = "pinchbench-runner"
DEFAULT_CONTAINER_PREFIX = "pinchbench-task"
QUEUE_DIR_NAME = "task-queue"

DEFAULT_PASSTHROUGH_ENV_KEYS = (
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "PINCHBENCH_JUDGE_API_KEY",
    "PINCHBENCH_TOKEN",
    "PINCHBENCH_OFFICIAL_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "BRAVE_API_KEY",
    "GOOGLE_WORKSPACE_CLI_TOKEN",
    "GOOGLE_WORKSPACE_CLI_CREDENTIALS_FILE",
)

ACTIVE_DOCKER_STATES = {"created", "running", "restarting", "paused"}


@dataclass
class TaskRun:
    task_id: str
    container_name: str
    output_dir_host: str
    output_dir_container: str
    status: str = "pending"
    launched_at: float | None = None
    finished_at: float | None = None
    container_id: str | None = None
    exit_code: int | None = None
    launch_error: str | None = None
    result_file: str | None = None
    score_pct: float | None = None
    completed_tasks: int | None = None
    total_tasks: int | None = None
    docker_log: str | None = None
    docker_inspect: str | None = None


@dataclass
class QueueState:
    version: int
    run_id: str
    image: str
    created_at: float
    results_root: str
    repo_root: str
    concurrency: int
    tasks_requested: list[str]
    env_keys: list[str]
    benchmark_command_template: list[str]
    runs: dict[str, TaskRun] = field(default_factory=dict)


def sanitize_name(value: str) -> str:
    sanitized = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value.strip()).strip("-._")
    if not sanitized:
        raise ValueError(f"Invalid empty name from {value!r}")
    return sanitized.lower()


def make_run_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def run_command(
    command: Sequence[str],
    *,
    capture_output: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    process_env = None
    if env is not None:
        process_env = os.environ.copy()
        process_env.update(env)
    return subprocess.run(
        list(command),
        capture_output=capture_output,
        text=True,
        check=False,
        env=process_env,
    )


def ensure_docker_available() -> None:
    if shutil.which("docker") is None:
        raise RuntimeError("docker CLI not found in PATH")
    result = run_command(["docker", "version", "--format", "{{.Server.Version}}"])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "docker daemon unavailable").strip()
        raise RuntimeError(f"Docker is not usable: {detail}")


def parse_env_assignment(raw: str) -> tuple[str, str]:
    if "=" not in raw:
        raise ValueError(f"Invalid --env assignment {raw!r}; expected KEY=VALUE")
    key, value = raw.split("=", 1)
    key = key.strip()
    if not key:
        raise ValueError(f"Invalid empty env key in {raw!r}")
    return key, value


def parse_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        if "=" not in stripped:
            raise ValueError(f"Invalid env file line {path}:{line_number}; expected KEY=VALUE")
        key, value = parse_env_assignment(stripped)
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {"'", '"'}
        ):
            value = value[1:-1]
        env[key] = value
    return env


def collect_env(
    pass_env: Sequence[str],
    explicit_env: Sequence[str],
    env_files: Sequence[Path],
) -> dict[str, str]:
    env: dict[str, str] = {}
    requested = list(dict.fromkeys([*DEFAULT_PASSTHROUGH_ENV_KEYS, *pass_env]))
    for key in requested:
        value = os.environ.get(key)
        if value:
            env[key] = value
    for path in env_files:
        env.update(parse_env_file(path.expanduser()))
    for raw in explicit_env:
        key, value = parse_env_assignment(raw)
        env[key] = value
    return env


def parse_task_csv(raw: str) -> list[str]:
    tasks = [part.strip() for part in raw.split(",") if part.strip()]
    if not tasks:
        raise ValueError("--tasks did not contain any task ids")
    return tasks


def read_task_file(path: Path) -> list[str]:
    tasks: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        item = line.split("#", 1)[0].strip()
        if item:
            tasks.append(item)
    if not tasks:
        raise ValueError(f"Task file is empty: {path}")
    return tasks


def read_manifest_tasks(manifest_path: Path) -> list[str]:
    if not manifest_path.exists():
        raise FileNotFoundError(f"Task manifest not found: {manifest_path}")
    tasks: list[str] = []
    seen: set[str] = set()
    pattern = re.compile(r"^\s*-\s+(task_[A-Za-z0-9_]+)\s*$")
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line)
        if not match:
            continue
        task_id = match.group(1)
        if task_id not in seen:
            tasks.append(task_id)
            seen.add(task_id)
    if not tasks:
        raise ValueError(f"No task ids found in manifest: {manifest_path}")
    return tasks


def resolve_tasks(args: argparse.Namespace, repo_root: Path) -> list[str]:
    selected: list[str] = []
    if args.all_tasks:
        selected.extend(read_manifest_tasks(repo_root / "skill" / "tasks" / "manifest.yaml"))
    if args.tasks:
        selected.extend(parse_task_csv(args.tasks))
    if args.task_file:
        selected.extend(read_task_file(args.task_file.expanduser()))
    if args.task:
        selected.extend(args.task)
    if not selected:
        raise ValueError(
            "Select tasks with --all-tasks, --tasks, --task, or --task-file"
        )

    tasks: list[str] = []
    seen: set[str] = set()
    for task_id in selected:
        normalized = task_id.strip()
        if not normalized or normalized in seen:
            continue
        tasks.append(normalized)
        seen.add(normalized)

    missing = [
        task_id
        for task_id in tasks
        if not (repo_root / "skill" / "tasks" / f"{task_id}.md").exists()
    ]
    if missing:
        raise FileNotFoundError("Unknown task ids: " + ", ".join(missing))
    return tasks


def queue_root(results_root: Path, run_id: str) -> Path:
    return results_root / QUEUE_DIR_NAME / run_id


def state_path(results_root: Path, run_id: str) -> Path:
    return queue_root(results_root, run_id) / "queue_state.json"


def save_state(path: Path, state: QueueState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(state)
    payload["runs"] = {task_id: asdict(run) for task_id, run in state.runs.items()}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def build_benchmark_command(
    args: argparse.Namespace,
    *,
    task_id: str,
    output_dir_container: str,
) -> list[str]:
    command = [
        "./scripts/run.sh",
        "--model",
        args.model,
        "--suite",
        task_id,
        "--output-dir",
        output_dir_container,
    ]
    if args.base_url:
        command.extend(["--base-url", args.base_url])
    if args.judge:
        command.extend(["--judge", args.judge])
    if args.judge_base_url:
        command.extend(["--judge-base-url", args.judge_base_url])
    if args.timeout_multiplier is not None:
        command.extend(["--timeout-multiplier", str(args.timeout_multiplier)])
    if args.runs is not None:
        command.extend(["--runs", str(args.runs)])
    if args.verbose:
        command.append("--verbose")
    if args.no_fail_fast:
        command.append("--no-fail-fast")
    if not args.upload:
        command.append("--no-upload")
    command.extend(args.benchmark_arg)
    return command


def build_container_shell(benchmark_command: Sequence[str], output_dir_container: str) -> str:
    # The benchmark command runs after cd /repo/skill, so its output path stays
    # relative. Preflight runs before that and must write to the mounted results
    # tree explicitly; otherwise the log is created in the container-only cwd.
    output_dir_abs = f"/repo/skill/{output_dir_container}"
    preflight_log = f"{output_dir_abs}/preflight.log"
    setup_parts = [
        "set -euo pipefail",
        "export PATH=/root/.local/bin:/usr/local/bin:$PATH",
        "git config --global --add safe.directory /repo >/dev/null 2>&1 || true",
        "git config --global --add safe.directory /repo/skill >/dev/null 2>&1 || true",
        f"mkdir -p {shlex.quote(output_dir_abs)}",
        f"bash /repo/scripts/preflight_bench_env.sh > {shlex.quote(preflight_log)} 2>&1 || true",
        "cd /repo/skill",
        shlex.join(list(benchmark_command)),
    ]
    return " && ".join(setup_parts)


def build_docker_command(
    *,
    args: argparse.Namespace,
    task_id: str,
    run_id: str,
    container_name: str,
    repo_root: Path,
    results_root: Path,
    env: dict[str, str],
    shell_command: str,
) -> list[str]:
    command = [
        "docker",
        "run",
        "-d",
        "--entrypoint",
        "/bin/bash",
        "--name",
        container_name,
        "--label",
        f"pinchbench.queue.run_id={run_id}",
        "--label",
        f"pinchbench.queue.task={task_id}",
        "-v",
        f"{repo_root}:/repo",
        "-v",
        f"{results_root}:/repo/skill/results",
    ]
    if args.mount_openclaw:
        openclaw_dir = Path.home() / ".openclaw"
        openclaw_dir.mkdir(parents=True, exist_ok=True)
        command.extend(["-v", f"{openclaw_dir}:/root/.openclaw"])
    for key in sorted(env):
        # Use "-e KEY" and pass values via the docker client's environment so
        # secrets are not exposed in the docker command line.
        command.extend(["-e", key])
    command.extend([args.image, "-lc", shell_command])
    return command


def docker_state(container_name: str) -> dict[str, Any]:
    result = run_command(["docker", "inspect", container_name, "--format", "{{json .State}}"])
    if result.returncode != 0:
        return {
            "exists": False,
            "status": "missing",
            "running": False,
            "exit_code": None,
            "error": (result.stderr or result.stdout or "").strip(),
        }
    state = json.loads(result.stdout.strip() or "{}")
    return {
        "exists": True,
        "status": state.get("Status", "unknown"),
        "running": bool(state.get("Running")),
        "exit_code": state.get("ExitCode"),
        "started_at": state.get("StartedAt"),
        "finished_at": state.get("FinishedAt"),
    }


def container_active(container_name: str) -> bool:
    state = docker_state(container_name)
    return bool(state.get("exists")) and state.get("status") in ACTIVE_DOCKER_STATES


def collect_docker_artifacts(run: TaskRun) -> None:
    output_dir = Path(run.output_dir_host)
    output_dir.mkdir(parents=True, exist_ok=True)

    log_path = output_dir / "docker.log"
    logs = run_command(["docker", "logs", run.container_name])
    log_text = logs.stdout or ""
    if logs.stderr:
        log_text += ("\n" if log_text else "") + "[docker logs stderr]\n" + logs.stderr
    log_path.write_text(log_text, encoding="utf-8")
    run.docker_log = str(log_path)

    inspect_path = output_dir / "docker.inspect.json"
    inspect = run_command(["docker", "inspect", run.container_name])
    inspect_text = inspect.stdout or inspect.stderr or ""
    try:
        inspect_payload = json.loads(inspect_text)
        for item in inspect_payload if isinstance(inspect_payload, list) else [inspect_payload]:
            if not isinstance(item, dict):
                continue
            config = item.get("Config")
            if not isinstance(config, dict):
                continue
            env_values = config.get("Env")
            if isinstance(env_values, list):
                redacted_env = []
                for raw in env_values:
                    if isinstance(raw, str) and "=" in raw:
                        key = raw.split("=", 1)[0]
                        redacted_env.append(f"{key}=<redacted>")
                    else:
                        redacted_env.append(raw)
                config["Env"] = redacted_env
        inspect_text = json.dumps(inspect_payload, indent=2) + "\n"
    except Exception:
        inspect_text = "<docker inspect redaction failed; raw inspect intentionally omitted>\n"
    inspect_path.write_text(inspect_text, encoding="utf-8")
    run.docker_inspect = str(inspect_path)


def remove_container(container_name: str) -> None:
    run_command(["docker", "rm", "-f", container_name])


def stop_container(container_name: str) -> None:
    if container_active(container_name):
        run_command(["docker", "stop", container_name], capture_output=True)


def find_latest_result_file(output_dir: Path) -> Path | None:
    candidates = sorted(
        (
            path
            for path in output_dir.glob("*.json")
            if path.name not in {"docker.inspect.json", "queue_state.json"}
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def compute_score_pct(result_data: dict[str, Any]) -> float | None:
    tasks = result_data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return None
    scores: list[float] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        grading = task.get("grading", {})
        if isinstance(grading, dict) and isinstance(grading.get("mean"), (int, float)):
            scores.append(float(grading["mean"]))
    if not scores:
        return None
    return sum(scores) / len(scores) * 100.0


def update_result_summary(run: TaskRun) -> None:
    result_file = find_latest_result_file(Path(run.output_dir_host))
    if result_file is None:
        return
    run.result_file = str(result_file)
    try:
        data = json.loads(result_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    if not isinstance(data, dict):
        return
    tasks = data.get("tasks")
    run.completed_tasks = data.get("completed_tasks")
    run.total_tasks = data.get("total_tasks")
    if isinstance(tasks, list):
        run.completed_tasks = run.completed_tasks if run.completed_tasks is not None else len(tasks)
        run.total_tasks = run.total_tasks if run.total_tasks is not None else len(tasks)
    run.score_pct = compute_score_pct(data)


def launch_task(
    *,
    args: argparse.Namespace,
    task_id: str,
    run_id: str,
    repo_root: Path,
    results_root: Path,
    env: dict[str, str],
) -> TaskRun:
    output_dir_host = queue_root(results_root, run_id) / task_id
    output_dir_host.mkdir(parents=True, exist_ok=True)
    output_dir_container = f"results/{QUEUE_DIR_NAME}/{run_id}/{task_id}"
    container_name = f"{sanitize_name(args.container_prefix)}-{run_id}-{sanitize_name(task_id)}"
    benchmark_command = build_benchmark_command(
        args,
        task_id=task_id,
        output_dir_container=output_dir_container,
    )
    shell_command = build_container_shell(benchmark_command, output_dir_container)
    docker_command = build_docker_command(
        args=args,
        task_id=task_id,
        run_id=run_id,
        container_name=container_name,
        repo_root=repo_root,
        results_root=results_root,
        env=env,
        shell_command=shell_command,
    )

    run = TaskRun(
        task_id=task_id,
        container_name=container_name,
        output_dir_host=str(output_dir_host),
        output_dir_container=output_dir_container,
    )
    result = run_command(docker_command, env=env)
    if result.returncode != 0:
        run.status = "launch_failed"
        run.launch_error = (result.stderr or result.stdout or "docker run failed").strip()
        run.finished_at = time.time()
        return run

    run.status = "running"
    run.launched_at = time.time()
    run.container_id = (result.stdout or "").strip()
    return run


def finalize_task(run: TaskRun, *, keep_container: bool) -> None:
    state = docker_state(run.container_name)
    run.finished_at = time.time()
    run.exit_code = state.get("exit_code")
    run.status = "finished" if run.exit_code == 0 else "failed"
    collect_docker_artifacts(run)
    update_result_summary(run)
    if not keep_container:
        remove_container(run.container_name)


def format_score(score: float | None) -> str:
    return "-" if score is None else f"{score:.1f}%"


def print_summary(state: QueueState) -> None:
    print("")
    print(f"Run ID:      {state.run_id}")
    print(f"State file:  {state_path(Path(state.results_root), state.run_id)}")
    print(f"Results dir: {queue_root(Path(state.results_root), state.run_id)}")
    print("")
    for task_id in state.tasks_requested:
        run = state.runs.get(task_id)
        if run is None:
            print(f"[pending] {task_id}")
            continue
        progress = "-"
        if run.completed_tasks is not None and run.total_tasks is not None:
            progress = f"{run.completed_tasks}/{run.total_tasks}"
        print(
            f"[{run.status}] {task_id} | exit={run.exit_code if run.exit_code is not None else '-'} "
            f"| progress={progress} | score={format_score(run.score_pct)}"
        )
        print(f"  output: {run.output_dir_host}")
        if run.result_file:
            print(f"  result: {run.result_file}")
        if run.launch_error:
            print(f"  error:  {run.launch_error}")


def queue_run(args: argparse.Namespace) -> int:
    if not args.model:
        raise ValueError("--model is required")
    if args.concurrency < 1:
        raise ValueError("--concurrency must be >= 1")

    repo_root = args.repo_root.resolve()
    results_root = args.results_root.resolve()
    if not (repo_root / "skill" / "scripts" / "run.sh").exists():
        raise FileNotFoundError(f"Repo root does not look like PinchBench: {repo_root}")

    tasks = resolve_tasks(args, repo_root)
    env = collect_env(args.pass_env, args.env, args.env_file)
    if args.judge_api_key:
        env["PINCHBENCH_JUDGE_API_KEY"] = args.judge_api_key
    if not args.dry_run and not args.allow_missing_model_auth and not any(
        key in env for key in ("OPENAI_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY")
    ):
        raise RuntimeError(
            "No model API credential found. Export OPENAI_API_KEY/OPENROUTER_API_KEY/"
            "ANTHROPIC_API_KEY on the remote host, pass --env KEY=VALUE, or rerun with "
            "--allow-missing-model-auth if credentials are supplied by mounted OpenClaw config."
        )
    run_id = args.run_id or make_run_id()
    command_template = build_benchmark_command(
        args,
        task_id="<task_id>",
        output_dir_container=f"results/{QUEUE_DIR_NAME}/{run_id}/<task_id>",
    )

    if args.dry_run:
        print(f"DRY RUN: {len(tasks)} task(s), concurrency={args.concurrency}, run_id={run_id}")
        print(f"Repo root:    {repo_root}")
        print(f"Results root: {results_root}")
        print(f"Image:        {args.image}")
        print(f"Env keys:     {', '.join(sorted(env)) or '-'}")
        print(f"Command:      {shlex.join(command_template)}")
        print("")
        for task_id in tasks:
            print(task_id)
        return 0

    ensure_docker_available()
    state = QueueState(
        version=1,
        run_id=run_id,
        image=args.image,
        created_at=time.time(),
        results_root=str(results_root),
        repo_root=str(repo_root),
        concurrency=args.concurrency,
        tasks_requested=tasks,
        env_keys=sorted(env.keys()),
        benchmark_command_template=command_template,
    )
    state_file = state_path(results_root, run_id)
    if state_file.exists():
        raise FileExistsError(f"Run state already exists: {state_file}")
    save_state(state_file, state)

    pending = deque(tasks)
    running: dict[str, TaskRun] = {}
    failures = 0

    print(f"Queued {len(tasks)} task(s), concurrency={args.concurrency}, run_id={run_id}")
    print(f"Results: {queue_root(results_root, run_id)}")

    try:
        while pending or running:
            while pending and len(running) < args.concurrency:
                task_id = pending.popleft()
                run = launch_task(
                    args=args,
                    task_id=task_id,
                    run_id=run_id,
                    repo_root=repo_root,
                    results_root=results_root,
                    env=env,
                )
                state.runs[task_id] = run
                save_state(state_file, state)
                if run.status == "running":
                    running[task_id] = run
                    print(f"[start] {task_id} -> {run.container_name}")
                else:
                    failures += 1
                    print(f"[launch_failed] {task_id}: {run.launch_error}")

            if not running:
                continue

            time.sleep(max(1.0, args.poll_interval))

            for task_id, run in list(running.items()):
                if container_active(run.container_name):
                    update_result_summary(run)
                    state.runs[task_id] = run
                    continue
                finalize_task(run, keep_container=args.keep_containers)
                state.runs[task_id] = run
                running.pop(task_id, None)
                if run.exit_code != 0:
                    failures += 1
                    print(f"[failed] {task_id} exit={run.exit_code} output={run.output_dir_host}")
                else:
                    print(
                        f"[done] {task_id} score={format_score(run.score_pct)} "
                        f"output={run.output_dir_host}"
                    )
                save_state(state_file, state)

            save_state(state_file, state)
    except KeyboardInterrupt:
        print("Interrupted; stopping running containers...", file=sys.stderr)
        for task_id, run in list(running.items()):
            stop_container(run.container_name)
            if container_active(run.container_name):
                continue
            finalize_task(run, keep_container=args.keep_containers)
            state.runs[task_id] = run
        save_state(state_file, state)
        print_summary(state)
        return 130

    print_summary(state)
    return 0 if failures == 0 else 1


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run PinchBench tasks as a bounded Docker queue."
    )
    parser.add_argument("--model", required=True, help="Model id passed to benchmark.py")
    parser.add_argument("--base-url", default=None, help="Custom OpenAI-compatible model endpoint")
    parser.add_argument("--judge", default=None, help="Judge model id")
    parser.add_argument("--judge-base-url", default=None, help="Custom OpenAI-compatible judge endpoint")
    parser.add_argument(
        "--judge-api-key",
        default=None,
        help="Judge endpoint API key. Passed to containers as PINCHBENCH_JUDGE_API_KEY.",
    )
    parser.add_argument("--image", default=DEFAULT_IMAGE, help=f"Docker image (default: {DEFAULT_IMAGE})")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help=f"Repo root (default: {REPO_ROOT})")
    parser.add_argument(
        "--results-root",
        type=Path,
        default=DEFAULT_RESULTS_ROOT,
        help=f"Host results root mounted into containers (default: {DEFAULT_RESULTS_ROOT})",
    )
    parser.add_argument("--container-prefix", default=DEFAULT_CONTAINER_PREFIX)
    parser.add_argument("--run-id", default=None, help="Optional explicit run id")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=10,
        help="Maximum running benchmark containers (default: 10)",
    )
    parser.add_argument("--poll-interval", type=float, default=10.0, help="Polling interval seconds")
    parser.add_argument(
        "--tasks",
        default=None,
        help="Comma-separated task ids.",
    )
    parser.add_argument("--task", action="append", default=[], help="Add one task id (repeatable)")
    parser.add_argument("--task-file", type=Path, default=None, help="File with one task id per line")
    parser.add_argument("--all-tasks", action="store_true", help="Queue every task in skill/tasks/manifest.yaml")
    parser.add_argument("--pass-env", action="append", default=[], help="Extra env var name to pass through")
    parser.add_argument("--env", action="append", default=[], help="Literal KEY=VALUE env assignment")
    parser.add_argument(
        "--env-file",
        action="append",
        type=Path,
        default=[],
        help="Read KEY=VALUE or export KEY=VALUE entries from a file without executing it.",
    )
    parser.add_argument(
        "--mount-openclaw",
        action="store_true",
        help="Mount host ~/.openclaw into each container for persistent OpenClaw config/skills.",
    )
    parser.add_argument("--timeout-multiplier", type=float, default=None)
    parser.add_argument("--runs", type=int, default=None)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--no-fail-fast", action="store_true")
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Allow benchmark upload. By default the queue appends --no-upload.",
    )
    parser.add_argument(
        "--benchmark-arg",
        action="append",
        default=[],
        help="Extra benchmark arg appended to every task command. Use --benchmark-arg=--flag for flags.",
    )
    parser.add_argument(
        "--keep-containers",
        action="store_true",
        help="Do not remove containers after completion. Logs/results are still collected.",
    )
    parser.add_argument(
        "--allow-missing-model-auth",
        action="store_true",
        help="Do not fail fast when no model API key env var is available.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve the queue and print the benchmark command template without starting Docker.",
    )
    return parser.parse_args(list(argv))


def main(argv: Iterable[str]) -> int:
    args = parse_args(argv)
    return queue_run(args)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

# PinchBench

This is a monorepo snapshot of the PinchBench `api`, `scripts`, and `skill` repositories, maintained for OpenClaw benchmark automation work.

## Layout

- `api/` - PinchBench API service.
- `scripts/` - benchmark orchestration scripts, including the task-level Docker queue runner.
- `skill/` - OpenClaw benchmark skill, tasks, grading, and runner image.

## Local Task Queue

```bash
docker build -t pinchbench-runner -f skill/Dockerfile.benchmark skill
python scripts/run_task_queue_docker.py --model openai/gpt-4o --task task_sanity --dry-run
```

Task queue outputs are written under `pb-results/task-queue/<run_id>/<task_id>/`.

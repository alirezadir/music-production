#!/usr/bin/env python3
"""Watch one local folder and stem newly added audio files sequentially."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from lalal_api import LalalError, SUPPORTED_AUDIO_EXTENSIONS, detect_audio_extension


STATE_VERSION = 1
DEFAULT_STEMS = ("vocals", "bass", "synth")


def log(message: str) -> None:
    timestamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    print(f"[{timestamp}] {message}", flush=True)


def discover_inputs(input_dir: Path) -> list[Path]:
    return sorted(
        (
            path
            for path in input_dir.iterdir()
            if path.is_file() and path.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS
        ),
        key=lambda path: path.name.casefold(),
    )


def file_signature(path: Path) -> dict[str, int]:
    stat = path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def signatures_match(record: dict, signature: dict[str, int]) -> bool:
    return (
        record.get("size") == signature["size"]
        and record.get("mtime_ns") == signature["mtime_ns"]
    )


def empty_state() -> dict:
    return {"version": STATE_VERSION, "files": {}}


def load_state(path: Path) -> dict:
    if not path.exists():
        return empty_state()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LalalError(f"cannot read watcher state {path}: {exc}") from exc
    if payload.get("version") != STATE_VERSION or not isinstance(
        payload.get("files"), dict
    ):
        raise LalalError(f"unsupported watcher state format: {path}")
    return payload


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def initialize_existing(input_dir: Path, state_path: Path) -> tuple[dict, int]:
    state = load_state(state_path)
    added = 0
    for path in discover_inputs(input_dir):
        if path.name in state["files"]:
            continue
        signature = file_signature(path)
        state["files"][path.name] = {
            **signature,
            "status": "baseline",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        added += 1
    save_state(state_path, state)
    return state, added


def load_env_file(path: Path | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if path is None or not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        if name not in {"LALAL_LICENSE", "LALALAI_LICENSE"}:
            continue
        values[name] = value.strip().strip("'\"")
    return values


class StemWatcher:
    def __init__(
        self,
        *,
        input_dir: Path,
        output_root: Path,
        state_path: Path,
        cli_path: Path,
        env_file: Path | None,
        stems: tuple[str, ...],
        splitter: str,
        stable_polls: int,
        settle_seconds: float,
        api_poll_interval: float,
        retry_failed: bool,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        self.input_dir = input_dir
        self.output_root = output_root
        self.state_path = state_path
        self.cli_path = cli_path
        self.stems = stems
        self.splitter = splitter
        self.stable_polls = stable_polls
        self.settle_ns = int(settle_seconds * 1_000_000_000)
        self.api_poll_interval = api_poll_interval
        self.retry_failed = retry_failed
        self.runner = runner
        self.state = load_state(state_path)
        self.candidates: dict[str, tuple[dict[str, int], int]] = {}
        self.environment = dict(os.environ)
        self.environment.update(load_env_file(env_file))
        if not self.environment.get("LALAL_LICENSE"):
            legacy = self.environment.get("LALALAI_LICENSE")
            if legacy:
                self.environment["LALAL_LICENSE"] = legacy
        if not self.environment.get("LALAL_LICENSE"):
            raise LalalError("LALAL_LICENSE is missing from the environment file")

    def _record(self, path: Path, signature: dict[str, int], status: str, **extra) -> None:
        self.state["files"][path.name] = {
            **signature,
            "status": status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            **extra,
        }
        save_state(self.state_path, self.state)

    def _process(self, path: Path, signature: dict[str, int], overwrite: bool) -> None:
        try:
            detect_audio_extension(path)
        except (LalalError, OSError) as exc:
            log(f"FAILED {path.name}: invalid or incomplete audio: {exc}")
            self._record(path, signature, "failed", error=str(exc))
            return

        output_dir = self.output_root / path.name
        command = [
            str(self.cli_path),
            str(path),
            *self.stems,
            "--output",
            str(output_dir),
            "--splitter",
            self.splitter,
            "--delete-remote",
            "--poll-interval",
            str(self.api_poll_interval),
            "--overwrite" if overwrite else "--resume",
        ]
        log(f"PROCESSING {path.name}")
        completed = self.runner(command, env=self.environment, check=False)
        if completed.returncode == 0:
            log(f"COMPLETE {path.name}")
            self._record(path, signature, "complete")
        else:
            message = f"lalal-stems exited with status {completed.returncode}"
            log(f"FAILED {path.name}: {message}; unchanged files will not auto-retry")
            self._record(path, signature, "failed", error=message)

    def scan(self, now_ns: int | None = None) -> int:
        now_ns = time.time_ns() if now_ns is None else now_ns
        inputs = discover_inputs(self.input_dir)
        visible = {path.name for path in inputs}
        for name in set(self.candidates) - visible:
            self.candidates.pop(name, None)

        processed = 0
        for path in inputs:
            signature = file_signature(path)
            record = self.state["files"].get(path.name)
            if record and signatures_match(record, signature):
                if record.get("status") in {"baseline", "complete"}:
                    self.candidates.pop(path.name, None)
                    continue
                if record.get("status") == "failed" and not self.retry_failed:
                    self.candidates.pop(path.name, None)
                    continue
            if now_ns - signature["mtime_ns"] < self.settle_ns:
                self.candidates.pop(path.name, None)
                continue

            previous = self.candidates.get(path.name)
            stable_count = (
                previous[1] + 1 if previous and previous[0] == signature else 1
            )
            self.candidates[path.name] = (signature, stable_count)
            if stable_count < self.stable_polls:
                continue

            overwrite = bool(record and not signatures_match(record, signature))
            self._process(path, signature, overwrite)
            self.candidates.pop(path.name, None)
            processed += 1
        return processed


def build_parser() -> argparse.ArgumentParser:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        prog="watch-stems",
        description="Watch a local folder and stem newly added audio files sequentially.",
    )
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--cli", type=Path, default=script_dir / "lalal-stems")
    parser.add_argument("--stems", nargs="+", default=list(DEFAULT_STEMS))
    parser.add_argument("--splitter", default="auto")
    parser.add_argument("--poll-interval", type=float, default=15.0)
    parser.add_argument("--stable-polls", type=int, default=3)
    parser.add_argument("--settle-seconds", type=float, default=30.0)
    parser.add_argument("--api-poll-interval", type=float, default=2.0)
    parser.add_argument("--initialize-existing", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    input_dir = args.input_dir.expanduser().resolve()
    if not input_dir.is_dir():
        print(f"ERROR: input directory not found: {input_dir}", file=sys.stderr)
        return 1
    if (
        args.poll_interval <= 0
        or args.stable_polls <= 0
        or args.settle_seconds < 0
        or args.api_poll_interval <= 0
    ):
        print("ERROR: watcher timing values must be positive", file=sys.stderr)
        return 1

    output_root = (
        args.output_root.expanduser().resolve()
        if args.output_root
        else input_dir / "LALAL-auto-stems"
    )
    state_path = (
        args.state_file.expanduser().resolve()
        if args.state_file
        else output_root / ".lalal-watch-state.json"
    )
    env_file = args.env_file.expanduser().resolve() if args.env_file else None
    cli_path = args.cli.expanduser().resolve()

    try:
        if args.initialize_existing or not state_path.exists():
            _, added = initialize_existing(input_dir, state_path)
            log(f"BASELINE recorded {added} existing audio files in {state_path}")
            if args.initialize_existing:
                return 0

        watcher = StemWatcher(
            input_dir=input_dir,
            output_root=output_root,
            state_path=state_path,
            cli_path=cli_path,
            env_file=env_file,
            stems=tuple(args.stems),
            splitter=args.splitter,
            stable_polls=args.stable_polls,
            settle_seconds=args.settle_seconds,
            api_poll_interval=args.api_poll_interval,
            retry_failed=args.retry_failed,
        )
        if args.once:
            watcher.scan()
            return 0

        log(
            f"WATCHING {input_dir} for {', '.join(args.stems)}; "
            "de-echo disabled"
        )
        while True:
            watcher.scan()
            time.sleep(args.poll_interval)
    except KeyboardInterrupt:
        log("STOPPED")
        return 0
    except (LalalError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

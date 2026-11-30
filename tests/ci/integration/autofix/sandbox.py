# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0 OR ISC

import itertools
import os
import platform
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import docker
from pydantic import BaseModel
from strands.sandbox.docker import DockerSandbox

from .git import Git
from .target import Environment, IntegrationTarget

_RUNNER_TIMEOUT = 3600
_CONTAINER_AWSLC = Path("/aws-lc")
_CONTAINER_SRC = Path("/autofix-src")
_REPORT_TAIL_LINES = 60
_REPORT_LINE_CHARS = 400
_REPLAY_START = "/tmp/autofix-replay-start"
_TEST_LOG_NAMES = ("test-suite.log", "testlog.txt", "LastTest.log")
_PRINT_TEST_LOGS_ON_FAILURE = (
    r'status=$?; [ "$status" = 0 ] || '
    rf"find / \( -path /proc -o -path /sys \) -prune -o -type f -newer {_REPLAY_START} "
    rf"\( {' -o '.join(f'-name {name}' for name in _TEST_LOG_NAMES)} \) "
    r"-exec echo '==> {} <==' \; -exec cat {} \;; "
    'exit "$status"'
)


class ReplayResult(BaseModel):
    passed: bool
    report: str


class Sandbox:
    """Give the harness separate methods to set up, run, and check the fix for one failed integration target."""

    def __init__(self, root: Path, target: IntegrationTarget, registry: str):
        """Clone aws-lc and the downstream repos at their failing commits, and set what the agent may edit.

        Raise ValueError if this machine's arch has no failed job, since a replay of no jobs would pass.
        """
        self.jobs = target.on(platform.machine())
        if not self.jobs:
            raise ValueError(f"{target.dir_name} has no failed CI job on {platform.machine()}")

        self.root = root.resolve()
        self.target = target
        self.images = f"{registry}/aws-lc"
        self.docker = docker.from_env()

        self.awslc = Git.clone(target.awslc, self.root / "aws-lc")
        self.src = self.root / "src"
        for repo in target.repos:
            Git.clone(repo, self.src / repo.name)
        self.git_repos = {"aws-lc", *(f"src/{repo.name}" for repo in target.repos)}
        self.siblings = target.required_siblings(self.awslc.path)

        patch_dirs = target.patch_dirs(self.awslc.path)
        for patch_dir in patch_dirs:
            (self.awslc.path / patch_dir).mkdir(exist_ok=True)
        self.editable = [*patch_dirs, target.runner]

        self.replay_logs = self.root / "replay-logs"
        self.replay_logs.mkdir()
        self._replay_numbers = itertools.count(1)

    @contextmanager
    def agent_container(self) -> Iterator[DockerSandbox]:
        """Start an idle container for the agent's tools to run in, and remove it on exit.

        Everything is read-only except the editable paths. The container has no network and no Linux capabilities.
        """
        container = self.docker.containers.run(
            f"{self.images}/{self.jobs[0].image}",
            ["sleep", "infinity"],
            working_dir=str(self.root),
            volumes=[
                f"{self.root}:{self.root}:ro",
                *(f"{self.awslc.path / path}:{self.awslc.path / path}:rw" for path in self.editable),
            ],
            network_mode="none",
            user=f"{os.getuid()}:{os.getgid()}",
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            detach=True,
        )
        try:
            yield DockerSandbox(container.name)
        finally:
            container.remove(force=True)

    @cache
    def replay(self, diff: str) -> ReplayResult:
        """Rerun this arch's failed CI jobs and required sibling jobs on a fresh aws-lc copy with the diff applied.

        The failed jobs use the local downstream repos. Each job's full output goes to a file in replay_logs, and the
        report holds only its exit code, the file path, and the end of the output. A failed job's output ends with
        the test harness logs, because a harness such as automake prints only "FAIL: <test>".
        """
        copy = self.awslc.copy(self.root)
        copy.apply(diff)
        number = next(self._replay_numbers)
        jobs = [(target, env) for target in [self.target, *self.siblings] for env in target.on(platform.machine())]
        passed, reports = True, []

        try:
            for target, env in jobs:
                git_env = Git.config_env({"safe.directory": "*"} | {
                    f"url.file://{_CONTAINER_SRC / repo.name}.insteadOf": repo.url for repo in target.repos
                })
                container = self.docker.containers.run(
                    f"{self.images}/{env.image}",
                    ["bash", "-c", f"touch {_REPLAY_START}; {target.script(env)}; {_PRINT_TEST_LOGS_ON_FAILURE}"],
                    working_dir=str(_CONTAINER_AWSLC),
                    volumes=[
                        f"{copy.path}:{_CONTAINER_AWSLC}:rw",
                        *(f"{copy.path / path}:{_CONTAINER_AWSLC / path}:ro" for path in [".git", *self.editable]),
                        f"{self.src}:{_CONTAINER_SRC}:ro",
                    ],
                    network_mode="bridge",
                    environment=env.env_vars | git_env,
                    sysctls={"net.ipv6.conf.all.disable_ipv6": "0"} if env.ipv6 else {},
                    security_opt=["no-new-privileges"],
                    init=True,
                    detach=True,
                )
                try:
                    exit_code = container.wait(timeout=_RUNNER_TIMEOUT)["StatusCode"]
                    passed &= exit_code == 0
                    log = self.replay_logs / f"{number}-{target.dir_name}-{env.image.replace(':', '-')}.log"
                    log.write_bytes(container.logs())
                    reports.append(self._job_report(target, env, exit_code, log))
                finally:
                    container.remove(force=True)
        finally:
            # Delete the copy from the container.
            self.docker.containers.run(
                f"{self.images}/{self.jobs[0].image}",
                ["find", str(_CONTAINER_AWSLC), "-mindepth", "1", "-delete"],
                volumes=[f"{copy.path}:{_CONTAINER_AWSLC}:rw"],
                network_mode="none",
                remove=True,
            )
            copy.path.rmdir()
        return ReplayResult(passed=passed, report="\n\n".join(reports))

    @staticmethod
    def _job_report(target: IntegrationTarget, env: Environment, exit_code: int, log: Path) -> str:
        """Return one job's exit code, its log path and size, and the end of its output with long lines cut."""
        lines = log.read_text(errors="replace").splitlines()
        tail = "\n".join(line[:_REPORT_LINE_CHARS] for line in lines[-_REPORT_TAIL_LINES:])
        return (f"{target.dir_name} {env.arch}/{env.image}: exit {exit_code}\n"
                f"Full output: {log} ({len(lines)} lines). Last {_REPORT_TAIL_LINES} lines:\n{tail}")

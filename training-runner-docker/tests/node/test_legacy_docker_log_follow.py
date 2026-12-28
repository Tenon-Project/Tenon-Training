"""Regression for the deployed Docker Runner log wire protocol."""
import sys
from unittest.mock import MagicMock
import pytest
from src.tests.plugin_modules import REPOSITORY_ROOT
NODE_REPOSITORY_ROOT = REPOSITORY_ROOT / "node"
assert (NODE_REPOSITORY_ROOT / "node_agent").is_dir(), NODE_REPOSITORY_ROOT
if str(NODE_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(NODE_REPOSITORY_ROOT))

from node_agent.plugins.docker_log_follow import DockerFollowIntegrityError, DockerLogBinding, follow_managed_logs
from node_agent.plugins.reliable_output import CHAIN_SEED, chain_step
from runner_docker_host_policy_fixture import PROFILE

NODE = "11111111-1111-1111-1111-111111111111"
JOB = "22222222-2222-2222-2222-222222222222"
PROJECT = "33333333-3333-3333-3333-333333333333"
HANDLE = "dispatch-" + "a" * 64
CID = "b" * 64

@pytest.mark.asyncio
async def test_p0_2_live_follow_clean_eof_skips_redundant_replay_but_reconnect_mismatch_fails_closed():
    binding = DockerLogBinding(
        job_id=JOB,
        project_id=PROJECT,
        node_uuid=NODE,
        exec_handle_id=HANDLE,
        container_id=CID,
        started_at="2026-01-01T00:00:00Z",
    )

    def make_attrs(running: bool) -> dict:
        return {
            "Id": CID,
            "Config": {
                "Labels": {
                    "sm.training.job_id": JOB,
                    "sm.training.project_id": PROJECT,
                    "sm.training.plugin": "training-runner-docker",
                    "sm.training.exec_handle_id": HANDLE,
                },
                "Tty": False,
            },
            "HostConfig": {
                "AutoRemove": False,
                "RestartPolicy": {"Name": "no"},
                "LogConfig": {"Type": "json-file", "Config": {"max-size": "32m", "max-file": "2", "compress": "false"}},
            },
            "RestartCount": 0,
            "State": {"Running": running, "Status": "running" if running else "exited", "StartedAt": "2026-01-01T00:00:00Z", "Restarting": False},
        }

    class FakeSpool:
        def __init__(self):
            self.seq = 0
            self.out = 0
            self.err = 0
            self.chain = CHAIN_SEED

        def capture_checkpoint(self):
            return (self.seq, self.out, self.err, self.chain)

        async def append(self, stream: str, data: bytes) -> int:
            offset = self.out if stream == "stdout" else self.err
            self.chain = chain_step(self.chain, stream, offset, data)
            s = self.seq
            self.seq += 1
            if stream == "stdout":
                self.out += len(data)
            else:
                self.err += len(data)
            return s

    # Case A: clean live follow through rotation to container exit -> no follow=False replay needed
    states = iter([make_attrs(True), make_attrs(False)])
    api = MagicMock()
    api.inspect_container.side_effect = lambda _cid: next(states)
    opened_follows: list[bool] = []
    closed_called = False

    class CleanSource:
        def __init__(self, _api, _binding, follow):
            opened_follows.append(follow)
            self._frames = iter([("stdout", b"chunk-1\n"), ("stdout", b"chunk-2\n")])

        def next_frame(self):
            return next(self._frames, None)

        def close(self):
            pass

        def abort(self):
            pass

    async def on_closed():
        nonlocal closed_called
        closed_called = True

    spool = FakeSpool()
    await follow_managed_logs(
        api, binding, spool, chain_seed=CHAIN_SEED, chain_step=chain_step,
        on_capture_closed=on_closed, source_factory=CleanSource, rotation_guard=lambda *_: True, profile=PROFILE,
    )
    assert opened_follows == [True]
    assert closed_called is True
    assert spool.seq == 2

    # Case B: mid-stream disconnect + rotated history shorter than checkpoint -> still raises integrity error
    states_b = iter([make_attrs(True), make_attrs(True), make_attrs(True)])
    api_b = MagicMock()
    api_b.inspect_container.side_effect = lambda _cid: next(states_b)
    attempt = 0

    class BrokenRotatedSource:
        def __init__(self, _api, _binding, follow):
            nonlocal attempt
            attempt += 1
            # First stream emits 2 chunks then drops; reconnect only has rotated tail
            self._frames = iter([("stdout", b"early-1\n"), ("stdout", b"early-2\n")] if attempt == 1 else [("stdout", b"rotated-tail\n")])

        def next_frame(self):
            return next(self._frames, None)

        def close(self):
            pass

        def abort(self):
            pass

    spool_b = FakeSpool()
    with pytest.raises(DockerFollowIntegrityError):
        await follow_managed_logs(
            api_b, binding, spool_b, chain_seed=CHAIN_SEED, chain_step=chain_step,
            on_capture_closed=on_closed, source_factory=BrokenRotatedSource, rotation_guard=lambda *_: True, profile=PROFILE,
        )

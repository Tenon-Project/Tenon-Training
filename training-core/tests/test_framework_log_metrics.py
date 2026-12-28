"""Deterministic synthetic SB3 console fixture and parser regression tests.

The values are deliberately chosen test data, not an assertion about a real run.
"""
from decimal import Decimal

from backend.services.framework_log_metrics import parse_framework_metrics

PPO = (
    b"------------------------------------------\n"
    b"| rollout/               |               |\n"
    b"|    ep_rew_mean         | -5.72         |\n"
    b"| time/                  |               |\n"
    b"|    iterations          | 1             |\n"
    b"|    total_timesteps     | 64            |\n"
    b"------------------------------------------\n"
    b"| train/                 |               |\n"
    b"|    loss                | 3.37          |\n"
    b"| time/                  |               |\n"
    b"|    iterations          | 2             |\n"
    b"|    total_timesteps     | 128           |\n"
    b"------------------------------------------\n"
)


def test_sb3_complete_console_tables_preserve_steps_values_and_anchors():
    results = parse_framework_metrics(PPO)
    assert [(m.draft.step, m.draft.name, m.draft.value) for m in results] == [
        (64, "sb3/rollout/ep_rew_mean", Decimal("-5.72")),
        (128, "sb3/train/loss", Decimal("3.37")),
    ]
    assert results[0].anchor < results[1].anchor == len(PPO)


def test_sb3_incomplete_table_does_not_invent_final_metric():
    incomplete = PPO[:PPO.rfind(b"------------------------------------------")]
    results = parse_framework_metrics(incomplete)
    assert [(m.draft.step, m.draft.name) for m in results] == [
        (64, "sb3/rollout/ep_rew_mean"),
    ]

"""Command-line options for the sessions that deliver water."""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .core.config import Config, ConfigError, load_config

RIG_PROFILE = Path(__file__).resolve().parents[2] / "config/rigs/pi5_reward.example.toml"
COMMANDS = ("spout-training", "reward-conditioning")
_COHORT_HELP = "folder with the mouse files; default: vstim_reward_assignments beside the sessions"


def add_behavior_parsers(commands: Any) -> None:
    training = commands.add_parser(
        "spout-training", help="teach a mouse to lick the spout for water"
    ).add_subparsers(dest="behavior_action", required=True)
    run = training.add_parser("run", help="run one training session")
    _add_run_options(run)
    run.add_argument("--max-rewards", type=int)
    run.add_argument("--interval-min-sec", type=float, dest="interval_min_s")
    run.add_argument("--interval-max-sec", type=float, dest="interval_max_s")
    run.add_argument("--criterion-window", type=int)
    run.add_argument("--criterion-fraction", type=float)
    run.add_argument(
        "--bait-mode",
        choices=("manual", "auto", "none"),
        help="drops before training: by key press (default), automatic, or none",
    )
    run.add_argument("--no-bait", action="store_const", const="none", dest="bait_mode")
    run.add_argument("--bait-drops", type=int, help="number of automatic drops")
    run.add_argument("--settle-sec", type=float, dest="settle_s", help="wait after automatic bait")
    run.add_argument(
        "--manual-start-delay-sec", type=float, dest="start_delay_s", help="wait after pressing S"
    )
    run.add_argument("--max-bait-water-ul", type=float)
    run.add_argument(
        "--simulate-licks",
        action="store_true",
        dest="simulate_retrieval",
        default=None,
        help="add a synthetic mouse to a dry run",
    )

    conditioning = commands.add_parser(
        "reward-conditioning", help="teach a mouse which images predict water, then reverse it"
    ).add_subparsers(dest="behavior_action", required=True)
    run = conditioning.add_parser("run", help="run one session: baseline, 500 trials, baseline")
    _add_run_options(run)
    run.add_argument("--cohort-dir", type=Path, help=_COHORT_HELP)
    run.add_argument(
        "--contingency-phase",
        choices=("acquisition", "reversal"),
        dest="phase",
        help="default: the phase this mouse is in",
    )
    run.add_argument(
        "--allow-phase-rollback", action="store_true", help="allow going back to acquisition"
    )
    run.add_argument(
        "--new-mouse", action="store_true", help="create the files of a mouse new to this task"
    )
    run.add_argument("--session-notes")
    run.add_argument("--iti-min-sec", type=float, dest="iti_min_s")
    run.add_argument("--iti-max-sec", type=float, dest="iti_max_s")
    run.add_argument("--pre-background-min", type=float)
    run.add_argument("--post-background-min", type=float)
    run.add_argument("--ttl", action="store_true", help="send a pulse at each image onset")
    run.add_argument(
        "--start-immediately",
        action="store_true",
        default=None,
        help="do not wait for Enter before the first baseline",
    )
    run.add_argument("--trials", type=int, dest="trial_limit", help="dry runs only: stop early")
    run.add_argument(
        "--simulate-licks", action="store_true", default=None, help="dry runs only: synthetic mouse"
    )
    inspect = conditioning.add_parser("inspect", help="show the phase and sessions of each mouse")
    inspect.add_argument("--mouse-id")
    inspect.add_argument("--config", type=Path, default=RIG_PROFILE, help="rig TOML profile")
    inspect.add_argument("--cohort-dir", type=Path, help=_COHORT_HELP)
    inspect.add_argument("--json", action="store_true", dest="as_json")


def _add_run_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--mouse-id", required=True)
    command.add_argument("--config", type=Path, default=RIG_PROFILE, help="rig TOML profile")
    command.add_argument("--output-root", type=Path)
    command.add_argument("--session-id")
    command.add_argument("--seed", type=int, help="repeat a schedule; default: a new random one")
    mode = command.add_mutually_exclusive_group()
    mode.add_argument(
        "--simulate", action="store_true", help="no hardware at all: neither screen nor valves"
    )
    mode.add_argument(
        "--simulate-gpio", action="store_true", help="real screen, simulated valves and licks"
    )
    mode.add_argument(
        "--experimental", action="store_true", help="real water; needs a calibrated rig profile"
    )
    command.add_argument("--cameras", action="store_true", help="record both configured cameras")
    command.add_argument("--native-binary", type=Path)
    command.add_argument("--json", action="store_true", dest="as_json")


def _mouse_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ConfigError("mouse ID may only contain letters, digits, '.', '_' and '-'")
    return value


def _run_config(args: argparse.Namespace) -> Config:
    config = load_config(args.config)
    if args.output_root is not None:
        config = replace(config, paths=replace(config.paths, output_root=args.output_root))
    return config


def _run_options(args: argparse.Namespace, **values: Any):
    from .protocols.behavior import RunOptions

    started = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return RunOptions(
        session_id=args.session_id or f"{args.mouse_id}_{args.command}_{started}",
        seed=random.SystemRandom().getrandbits(32) if args.seed is None else args.seed,
        simulate=args.simulate,
        simulate_gpio=args.simulate_gpio,
        experimental=args.experimental,
        use_cameras=args.cameras,
        native_binary=args.native_binary,
        **values,
    )


def _spout_training(args: argparse.Namespace) -> int:
    from .protocols.behavior import settings_from_config
    from .protocols.spout_training import SpoutTrainingSettings
    from .protocols.spout_training.runner import run_spout_training

    config = _run_config(args)
    if args.max_bait_water_ul is not None:
        config = replace(
            config,
            operator_controls=replace(
                config.operator_controls, max_manual_bait_water_ul=args.max_bait_water_ul
            ),
        )
    options = _run_options(args)
    names = (
        "max_rewards", "interval_min_s", "interval_max_s", "criterion_window",
        "criterion_fraction", "bait_mode", "bait_drops", "settle_s", "start_delay_s",
        "simulate_retrieval",
    )
    settings = settings_from_config(
        SpoutTrainingSettings,
        config,
        "spout-training",
        mouse_id=_mouse_id(args.mouse_id),
        seed=options.seed,
        **{name: getattr(args, name) for name in names},
    )
    return _finish(args, run_spout_training(config, settings, options))


def _cohort_root(args: argparse.Namespace) -> Path:
    # From the profile, not --output-root: a mouse's files must not move with one session.
    root = load_config(args.config).paths.output_root
    return args.cohort_dir or root.parent / "vstim_reward_assignments"


def _reward_conditioning(args: argparse.Namespace) -> int:
    from .protocols.behavior import settings_from_config
    from .protocols.reward_conditioning.runner import ConditioningSettings, run_reward_conditioning

    config = _run_config(args)
    options = _run_options(args, use_ttl=args.ttl)
    names = (
        "phase", "session_notes", "iti_min_s", "iti_max_s", "start_immediately",
        "trial_limit", "simulate_licks",
    )
    settings = settings_from_config(
        ConditioningSettings,
        config,
        "reward-conditioning",
        mouse_id=_mouse_id(args.mouse_id),
        seed=options.seed,
        # Never taken from a profile: these change what a mouse has learned to expect.
        allow_phase_rollback=args.allow_phase_rollback,
        new_mouse=args.new_mouse,
        pre_gray_s=None if args.pre_background_min is None else args.pre_background_min * 60,
        post_gray_s=None if args.post_background_min is None else args.post_background_min * 60,
        **{name: getattr(args, name) for name in names},
    )
    return _finish(
        args, run_reward_conditioning(config, settings, options, cohort_root=_cohort_root(args))
    )


def _inspect_cohort(args: argparse.Namespace) -> int:
    from .protocols.reward_conditioning.cohort import CohortStore

    root = _cohort_root(args)
    states, unreadable = CohortStore(root).states()
    if args.mouse_id is not None:
        states = [state for state in states if state.get("mouse_id") == args.mouse_id]
    for problem in unreadable:
        print(f"skipped: {problem}", file=sys.stderr)
    if args.as_json:
        print(json.dumps(states, indent=2, sort_keys=True))
    else:
        for state in states:
            print(
                f"{state.get('mouse_id')}: {state.get('current_phase')}, "
                f"{state.get('completed_session_count', 0)} completed session(s), "
                f"last {state.get('last_completed_utc_iso') or 'never'}"
            )
    if not states:
        print(f"no mouse files found in {root}", file=sys.stderr)
        return 1
    return 0


def _finish(args: argparse.Namespace, result: Any) -> int:
    if args.as_json:
        print(
            json.dumps(
                {
                    "status": result.status,
                    "session_root": str(result.session_root),
                    "error": result.error,
                    **result.report,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"{result.status}: {result.session_root}")
        if result.error:
            print(result.error, file=sys.stderr)
    if result.ok and not result.report.get("qc_pass"):
        print("the session finished, but its quality checks failed; see *_session_qc.json",
              file=sys.stderr)
        return 1
    return 0 if result.ok else 1


def behavior_command(args: argparse.Namespace) -> int:
    try:
        if args.command == "spout-training":
            return _spout_training(args)
        if args.behavior_action == "inspect":
            return _inspect_cohort(args)
        return _reward_conditioning(args)
    except (OSError, TypeError, ValueError, RuntimeError, ImportError) as exc:
        print(f"{args.command} failed: {exc}", file=sys.stderr)
        return 2

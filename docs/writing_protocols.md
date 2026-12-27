# Writing a protocol

Start with [minimal_session.py](../examples/minimal_session.py). Load a TOML
profile with `rpi_vstim.session.load_config`, choose a unique session ID, and
call `new_session`. `write_initial_outputs()` creates the self-contained
directory. Write a deterministic plan with `write_plan()` before frames.
`rpi_vstim.display` exposes fake and KMS backends; `open(config.display)`,
`present`/`present_color`/`present_sequence`, and `close()` are the basic shape.

Emit ordinary events with `SessionOutput.record_event`. Integrated
timing-sensitive protocols use `rpi_vstim.events.UnifiedEventStream` and
`SessionClock` for bounded JSONL handoff without disk I/O in callbacks.
Select cameras in `config.cameras.devices` and resolve stable identities
before creating `LocalCameraSupervisor`. Select inputs in rig config or
explicitly as in [gpio_input.py](../examples/gpio_input.py). Output services
require configured roles, safe polarity, and deliberate activation.

Use `try/finally` around acquired services. On Ctrl-C, stop cameras, close
display/GPIO, mark `ABORTED`, then close outputs. Mark `COMPLETE` only after
required services and cleanup succeed; failures become `FAILED` or
`CLEANUP_FAILED`. Production `core.lifecycle`/`core.runtime` implements these
boundaries. `protocols.base.ExperimentProtocol` describes `build_plan` and
`run`; registration is explicit in `protocols/__init__.py`. A new protocol
can also be a normal script using the public service modules.

The [natural-image protocol](../src/rpi_vstim/protocols/natural_images/) shows
deterministic planning and selection. Its current Pi 5 runner in
`core.natural_image_demo` integrates KMS, cameras, licks, logs, and storage.
The images are in `assets/natural_images/stringer_natimg2800_center_crop/`, under their
own license (CC BY-NC 4.0); a profile can name another folder with `asset_root`.

A protocol that gives water uses `protocols.behavior.BehaviorSession`, which runs the
display, the valve and lick process, and the cameras together, and closes the valves first
whatever ends the session. A protocol provides three things: its plan, a function that runs
in the main thread, and a function that writes its files. [Spout
training](../src/rpi_vstim/protocols/spout_training/runner.py) is the shorter example. Use
`BehaviorSession.record` for events, and time actions from the flip that the display
reports, never from when a frame was sent.

The new visual-mapping runners demonstrate pre-rendered, checksum-validated
frame caches on the existing KMS/session/camera/event services. See [drifting
gratings](drifting_gratings.md) and [retinotopy](retinotopy.md) for configuration,
session artifacts, and short Pi smoke commands. For exact onsets, use the recorded
photodiode as described in [timing](timing.md#aligning-with-other-recordings). A new
session type should run `core.clock_check.ClockCheck` when it starts and ends.

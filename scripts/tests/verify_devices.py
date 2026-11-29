#!/usr/bin/env python3
"""Verify production device transitions against saved contracts, or run native fixtures."""
from pathlib import Path
import argparse
import json
import subprocess
import sys

import script_paths  # noqa: F401 -- shared compiler selection
from toolchain import add_compiler_arguments, compiler_from_arguments

ROOT = Path(__file__).resolve().parents[2]
PROOF_TIMEOUT_SECONDS = 360  # Verifier's 300-second invocation budget plus driver cleanup.
NATIVE_TIMEOUT_SECONDS = 120  # Bound compilation and fixtures for each small source group.
LOG_TAIL_CHARACTERS = 6000  # Keep failure summaries readable; the complete log is retained.
EXECUTION_CHECKS_PER_ROOT = 12  # Supplemental interpreter samples, never a proof substitute.
HOL4_TIMEOUT_SECONDS = 900  # Export, Holmake build and independent replay of each handwritten claim.
# Each source is also compiled into its ordinary production module. No copied
# implementation, host adapter, or permissive model stub enters these proofs.
# A suite lists (module, sources, verified roots); every source of a suite is
# compiled into one verification run, so shared constants are defined once.
SUITES = {
    "msix": ("pci", ("src/devices/pci/msix_state.yugo",), ("msix_entry_access", "msix_select", "msix_signal", "msix_deliver")),
    "status": ("virtio", ("src/devices/virtio/status.yugo",), (
        "status_write", "status_running", "negotiated_page", "negotiation_valid", "feature_write",
        "reset_negotiation_valid", "features_before_negotiation", "needs_reset_keeps_negotiation")),
    "queue": ("virtio", ("src/devices/virtio/queue_state.yugo",), (
        "queue_size_valid", "append_chain_bytes", "chain_has_room", "extend_chain",
        "claim_descriptor", "overlap", "available_distance", "next_ring_index")),
    "block": ("virtio", ("src/devices/virtio/block_state.yugo",), ("block_chunk", "block_submitted", "block_completed", "block_used_length", "block_cancel")),
    # The queue's checkpoint invariant uses the controller's advertised
    # depth/vector limits, so their production definitions are compiled too.
    "nvme": ("nvme", ("src/devices/nvme/encoding.yugo", "src/devices/nvme/queue_state.yugo"), ("consume_completions", "publish_completion")),
    "xhci": ("xhci", ("src/devices/xhci/event_state.yugo",), ("event_disposition", "event_published", "event_released")),
    "gic": ("devices", ("src/devices/arm/gic_bank.yugo", "src/devices/arm/gic_priority.yugo"), (
        "GicBank.line", "GicBank.candidates", "GicBank.read_bitmap", "GicBank.write_bitmap",
        "active_priorities_consistent", "stack_running_priority", "activate_priority", "drop_active_priority",
        "masked_group_priority", "clamped_binary_point", "admitted_by_gate", "listed_intid",
        "highest_priority_wired_interrupt")),
    "gic_lpi": ("devices.arm", ("src/devices/arm/gic_lpi_state.yugo",), (
        "Lpis.valid_checkpoint", "Lpis.find", "Lpis.erase")),
    "zscc_receive": ("zscc", ("src/devices/zscc/receive.yugo",), (
        "ReceiveFifo.push", "ReceiveFifo.receive_wire", "ReceiveFifo.front", "ReceiveFifo.clear_front_errors",
        "ReceiveFifo.pop")),
    "openpic_timer": ("powermac", ("src/machines/powermac/openpic_timer.yugo",), (
        "OpenPicTimer.running", "OpenPicTimer.reload_count", "OpenPicTimer.write_base", "OpenPicTimer.advance")),
    "rtc": ("devices", ("src/devices/arm/rtc.yugo",), (
        "Rtc.valid_checkpoint", "Rtc.irq", "Rtc.match_distance", "Rtc.tick", "Rtc.deadline", "Rtc.compare_now",
        "Rtc.access", "Rtc.write", "reset_rtc", "rtc")),
    "timer": ("devices", ("src/devices/arm/timer.yugo",), (
        "timer_selector", "Timer.valid_checkpoint", "Timer.armed", "Timer.asserted", "Timer.read", "Timer.write")),
    # The receive timeout divides by the board's fixed UARTCLK from map.yugo.
    "uart_receive": ("devices", ("src/devices/arm/map.yugo", "src/devices/arm/uart_receive.yugo"), (
        "ReceiveFifo.valid_checkpoint", "ReceiveFifo.full", "ReceiveFifo.push", "ReceiveFifo.pop",
        "receive_interrupt_level", "receive_timeout_ticks")),
    "its": ("devices", ("src/devices/arm/its_state.yugo",), (
        "ItsState.valid_checkpoint", "ItsState.queue_bytes", "ItsState.descriptor", "ItsState.access",
        "ItsState.next_command", "ItsState.complete_command", "its_table_entry", "its_event_entry",
        "its_interrupt_table_bytes")),
}
# Change executable bodies only; retain the original contract manifest. An
# expected failure must be 'unproven', not a parser error or a timeout.
# (suite, name, verified root, source, original text, faulty text)
MUTATIONS = (
    ("msix", "pending_not_cleared", "msix_deliver", "src/devices/pci/msix_state.yugo", "vector.pending = false\n    return .some", "vector.pending = true\n    return .some"),
    ("status", "ignore_reset_gate", "status_running", "src/devices/virtio/status.yugo", "(driver_ok | features_ok | needs_reset | failed) ==", "(driver_ok | features_ok | failed) =="),
    # Keep FEATURES_OK for a driver that never set DRIVER.
    ("status", "features_ok_without_driver", "status_write", "src/devices/virtio/status.yugo",
     "if requested & driver == 0 || negotiated & ~offered != 0", "if negotiated & ~offered != 0"),
    # Restore FEATURES_OK without VERSION_1.
    ("status", "restore_without_version_1", "negotiation_valid", "src/devices/virtio/status.yugo",
     "return status & driver != 0 && negotiated & ~offered == 0 && negotiated & version_1 != 0",
     "return status & driver != 0 && negotiated & ~offered == 0"),
    # Let the driver change features after FEATURES_OK.
    ("status", "features_after_negotiation", "feature_write", "src/devices/virtio/status.yugo",
     "if status & features_ok != 0 { return .after_negotiation }", "if status & features_ok != 0 && page > 1 { return .after_negotiation }"),
    ("queue", "accept_unnegotiated_flags", "extend_chain", "src/devices/virtio/queue_state.yugo", "if flags & ~u16(3) != 0 { return .flags }", "if flags & ~u16(3) != 0 { return .accepted }"),
    ("block", "advance_extra_byte", "block_completed", "src/devices/virtio/block_state.yugo", "state.done += state.inflight", "state.done += state.inflight + 1"),
    ("block", "count_status_across_gap", "block_used_length", "src/devices/virtio/block_state.yugo", "return .some(u32(prefix))", "return .some(u32(prefix + 1))"),
    ("nvme", "forget_phase_wrap", "publish_completion", "src/devices/nvme/queue_state.yugo", "queue.phase = !queue.phase", "queue.phase = queue.phase"),
    ("xhci", "forget_full_release", "event_released", "src/devices/xhci/event_state.yugo", "cursor.full = false", "cursor.full = cursor.full"),
    # Accept a priority that cannot preempt, so nesting is unbounded again.
    ("gic", "activate_without_preemption", "activate_priority", "src/devices/arm/gic_priority.yugo",
     "if active.depth > 0 && group_priority >= active.priorities[active.depth - 1] { return false }", ""),
    ("gic", "deliver_active_interrupt", "GicBank.candidates", "src/devices/arm/gic_bank.yugo",
     "(self.levels & ~self.edges)) & self.enabled & self.group & ~self.active",
     "(self.levels & ~self.edges)) & self.enabled & self.group"),
    ("gic", "clear_enable_sets_bits", "GicBank.write_bitmap", "src/devices/arm/gic_bank.yugo",
     "case gic_icenable: self.enabled &= ~bits", "case gic_icenable: self.enabled |= bits"),
    ("gic", "prefer_later_equal_priority", "highest_priority_wired_interrupt", "src/devices/arm/gic_priority.yugo",
     "if best == gic_spurious_intid || priority < best_priority {", "if best == gic_spurious_intid || priority <= best_priority {"),
    ("gic_lpi", "accept_duplicate_lpi", "Lpis.valid_checkpoint", "src/devices/arm/gic_lpi_state.yugo",
     "if self.pending.at(earlier).pointee.id == id {",
     "if self.pending.at(earlier).pointee.id == id && id == gic_lpi_first {"),
    ("gic_lpi", "erase_copies_removed_entry", "Lpis.erase", "src/devices/arm/gic_lpi_state.yugo",
     "let moved = self.pending.at(last).pointee", "let moved = self.pending.at(index).pointee"),
    ("zscc_receive", "overrun_replaces_oldest", "ReceiveFifo.receive_wire", "src/devices/zscc/receive.yugo",
     "let youngest = (self.head + self.count - 1) % escc_receive_slots", "let youngest = self.head"),
    ("zscc_receive", "pop_keeps_head", "ReceiveFifo.pop", "src/devices/zscc/receive.yugo",
     "self.head = (self.head + 1) % escc_receive_slots", "self.head = self.head % escc_receive_slots"),
    ("openpic_timer", "reload_on_running_write", "OpenPicTimer.write_base", "src/machines/powermac/openpic_timer.yugo",
     "if enabling && !self.running() {", "if enabling {"),
    ("openpic_timer", "toggle_on_odd_extra_periods", "OpenPicTimer.advance", "src/machines/powermac/openpic_timer.yugo",
     "if additional_expiries % 2 == 0 { self.toggled = !self.toggled }", "if additional_expiries % 2 == 1 { self.toggled = !self.toggled }"),
    # Lose the carried sub-second phase, so batching elapsed time changes RTCDR.
    ("rtc", "drop_carried_phase", "Rtc.tick", "src/devices/arm/rtc.yugo",
     "let elapsed_seconds = elapsed_ticks / self.frequency_hz + remainder / self.frequency_hz",
     "let elapsed_seconds = elapsed_ticks / self.frequency_hz"),
    # Wake at the next whole second boundary as if the phase were zero.
    ("rtc", "deadline_ignores_phase", "Rtc.deadline", "src/devices/arm/rtc.yugo",
     "let remaining_ticks = self.match_distance() * self.frequency_hz - self.fraction_ticks",
     "let remaining_ticks = self.match_distance() * self.frequency_hz"),
    # Deliberately acknowledge on zero, which must have no effect.
    ("rtc", "clear_on_zero_write", "Rtc.write", "src/devices/arm/rtc.yugo",
     "case rtc_icr: if value == rtc_one_bit { self.raw_interrupt = false }", "case rtc_icr: self.raw_interrupt = false"),
    # Keep counting from the old value when CR is rewritten after enable.
    ("rtc", "keep_time_on_control_rewrite", "Rtc.write", "src/devices/arm/rtc.yugo",
     "if self.enabled { self.seconds = 0; self.fraction_ticks = 0 }", "if self.enabled { self.fraction_ticks = 0 }"),
    # Treat TVAL as an unsigned interval, so negative TVAL writes land 4 Gi ticks late.
    ("timer", "tval_without_sign_extension", "Timer.write", "src/devices/arm/timer.yugo",
     "self.compare = now &+ u64(truncating: i64(i32(truncating: value)))", "self.compare = now &+ (value & timer_value_bits)"),
    ("timer", "status_ignores_enable", "Timer.read", "src/devices/arm/timer.yugo",
     "let expired = self.control & timer_enable != 0 && now >= self.compare", "let expired = now >= self.compare"),
    ("timer", "store_status_bit", "Timer.write", "src/devices/arm/timer.yugo",
     "case timer_control_register: self.control = value & (timer_enable | timer_mask)",
     "case timer_control_register: self.control = value & (timer_enable | timer_mask | timer_status)"),
    # Let IMASK fail to suppress the interrupt output.
    ("timer", "masked_timer_asserts", "Timer.asserted", "src/devices/arm/timer.yugo",
     "return self.armed() && now >= self.compare", "return self.control & timer_enable != 0 && now >= self.compare"),
    # Detect a full FIFO by equality, so a holding register left over-full overwrites a byte.
    ("uart_receive", "full_by_equality", "ReceiveFifo.push", "src/devices/arm/uart_receive.yugo",
     "if self.full(capacity) { return false }", "if self.count == capacity { return false }"),
    ("uart_receive", "pop_keeps_head", "ReceiveFifo.pop", "src/devices/arm/uart_receive.yugo",
     "self.head = (self.head + 1) % uart_fifo_bytes", "self.head = self.head % uart_fifo_bytes"),
    ("uart_receive", "reserved_level_wraps", "receive_interrupt_level", "src/devices/arm/uart_receive.yugo",
     "return thresholds[if level < 5 { level } else { 4 }]", "return thresholds[level % 5]"),
    # Forget the 32 bit periods and 16 samples per bit in the receive timeout.
    ("uart_receive", "timeout_one_divisor", "receive_timeout_ticks", "src/devices/arm/uart_receive.yugo",
     "let ticks = frequency * periods_per_divisor * divisor / uart_clock_hz", "let ticks = frequency * divisor / uart_clock_hz"),
    # Accept any CREADR below the queue end, including a misaligned one.
    ("its", "checkpoint_accepts_misaligned_reader", "ItsState.valid_checkpoint", "src/devices/arm/its_state.yugo",
     "let whole_command_in_queue = self.reader % its_command_bytes == 0 && self.reader < self.queue_bytes()",
     "let whole_command_in_queue = self.reader < self.queue_bytes()"),
    # A new command queue that keeps the old read pointer.
    ("its", "cbaser_keeps_reader", "ItsState.queue_access", "src/devices/arm/its_state.yugo",
     "        self.reader = 0\n        self.stalled = false\n", "        self.stalled = false\n"),
    # Restart a stalled queue on any CWRITER write except one with Retry.
    ("its", "retry_inverted", "ItsState.writer_access", "src/devices/arm/its_state.yugo",
     "if incoming & its_retry != 0 { self.stalled = false }", "if incoming & its_retry == 0 { self.stalled = false }"),
    ("its", "swapped_table_types", "ItsState.descriptor", "src/devices/arm/its_state.yugo",
     "let kind: u64 = if index == 0 { its_device_table_type } else { its_collection_table_type }",
     "let kind: u64 = if index == 0 { its_collection_table_type } else { its_device_table_type }"),
    ("its", "quiescent_ignores_stall", "ItsState.control_access", "src/devices/arm/its_state.yugo",
     "let quiescent = !self.enabled || self.reader == self.writer || self.stalled",
     "let quiescent = !self.enabled || self.reader == self.writer"),
    # Keep executing commands after a stall.
    ("its", "run_while_stalled", "ItsState.next_command", "src/devices/arm/its_state.yugo",
     "if !self.enabled || self.stalled || self.queue & its_valid == 0", "if !self.enabled || self.queue & its_valid == 0"),
    # Step past the end of the queue instead of wrapping.
    ("its", "reader_without_wrap", "ItsState.complete_command", "src/devices/arm/its_state.yugo",
     "self.reader = (self.reader + its_command_bytes) % self.queue_bytes()", "self.reader = self.reader + its_command_bytes"),
    # Allow the entry just past the table's last page.
    ("its", "entry_past_table", "its_table_entry", "src/devices/arm/its_state.yugo",
     "if offset >= size { return .none }", "if offset > size { return .none }"),
    # Allow event 2^bits, one past the device's interrupt translation table.
    ("its", "event_past_device_table", "its_event_entry", "src/devices/arm/its_state.yugo",
     "if bits > its_event_bits || event >= (u64(1) << bits)", "if bits > its_event_bits || event > (u64(1) << bits)"),
)
# Concrete sampling can be inconclusive for the 64-INTID quantifiers despite a complete proof.
INCONCLUSIVE_SAMPLES_TOLERATED = {"devices.highest_priority_wired_interrupt"}
# Handwritten HOL4 theorems about the exported executable semantics, for
# properties the solver handles poorly (several transitions, division by a
# symbolic value). (suite, exported functions, theorem files, required claims)
HOL4_THEOREMS = (
    ("openpic_timer", ("powermac.OpenPicTimer.advance",),
     ("verification/hol4/TimerCountScript.sml", "verification/hol4/OpenPicTimerScript.sml"),
     ("TimerCount.count_advance_additive", "OpenPicTimer.advance_exec_model", "OpenPicTimer.advance_exec_additive")),
    ("rtc", ("devices.Rtc.tick", "devices.Rtc.deadline"),
     ("verification/hol4/Pl031CountScript.sml", "verification/hol4/Pl031Script.sml"),
     ("Pl031Count.rtc_count_additive", "Pl031.tick_exec_model", "Pl031.tick_exec_additive",
      "Pl031.deadline_exec_model", "Pl031.deadline_exec_exact")),
)
# DSL refinements checked by HOL4 against the executable code. (suite, refinement)
HOL4_REFINEMENTS = (("xhci", "xhci.EventRingProducer"),)


def execute(command, log, timeout=PROOF_TIMEOUT_SECONDS):
    with log.open("w") as output:
        try:
            result = subprocess.run(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"deadline exceeded; see {log}") from error
    return result.returncode


def report_failure(log, report=None):
    if report and report.exists():
        data = json.loads(report.read_text())
        for function in data.get("functions", []):
            if function["status"] != "proved":
                print(f"  {function['name']}: {function['status']}", file=sys.stderr)
                for goal in function.get("obligations", []):
                    if goal["status"] != "proved":
                        print(f"    {goal['id']}: {goal.get('reason', '')}", file=sys.stderr)
    print(log.read_text()[-LOG_TAIL_CHARACTERS:], file=sys.stderr)
    raise RuntimeError(f"verification/check failed; see {log}")


def check_hol4(args, base, sources, suite, stem, output, summary):
    prover = ["--verify", "--verify-solver", args.solver, "--verify-proof-backend", "hol4",
              "--verify-hol4", str(args.hol4.resolve()), "--verify-json"]
    source_paths = [str(ROOT / source) for source in sources]
    for owner, functions, theorem_files, required in HOL4_THEOREMS:
        if owner != suite:
            continue
        report = output / f"{stem}-hol4-theorems.json"
        log = output / f"{stem}-hol4-theorems.log"
        report.unlink(missing_ok=True)
        command = base + prover
        for function in functions:
            command += ["--verify-translate", function]
        for theorem_file in theorem_files:
            command += ["--verify-theorems", str(ROOT / theorem_file)]
        if execute(command + ["-o", str(report)] + source_paths, log, timeout=HOL4_TIMEOUT_SECONDS) or not report.exists():
            report_failure(log)
        claims = {claim["name"]: claim for claim in json.loads(report.read_text()).get("theorems", [])}
        unchecked = [name for name, claim in claims.items() if claim["status"] != "checked"]
        missing = [name for name in required if name not in claims]
        if unchecked or missing:
            print(f"  HOL4 unchecked: {unchecked}; missing: {missing}", file=sys.stderr)
            report_failure(log)
        summary.setdefault("hol4_theorems", []).extend(sorted(claims))
        print(f"  HOL4: {len(claims)} handwritten theorems checked, including {', '.join(required)}", flush=True)
    for owner, refinement in HOL4_REFINEMENTS:
        if owner != suite:
            continue
        report = output / f"{stem}-hol4-refinement.json"
        log = output / f"{stem}-hol4-refinement.log"
        report.unlink(missing_ok=True)
        command = base + prover + ["--verify-refine", refinement, "-o", str(report)] + source_paths
        if execute(command, log, timeout=HOL4_TIMEOUT_SECONDS) or not report.exists():
            report_failure(log)
        claims = json.loads(report.read_text()).get("refinements", [])
        if not claims or any(claim["status"] != "checked" for claim in claims):
            report_failure(log)
        summary.setdefault("hol4_refinements", []).append(refinement)
        print(f"  HOL4: refinement {refinement} checked ({len(claims)} claims)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_compiler_arguments(parser)
    parser.add_argument("--solver", default="z3")
    parser.add_argument("--output", type=Path, default=ROOT / "build/verification")
    parser.add_argument("--suite", action="append", choices=SUITES)
    parser.add_argument("--profile", action="append", choices=("debug", "release"))
    parser.add_argument("--native-only", action="store_true", help="run independent native fixtures without a solver")
    parser.add_argument("--write-manifests", action="store_true", help="explicitly replace the contract baselines for review")
    parser.add_argument("--mutations", action="store_true", help="also require counterexamples for deliberate implementation faults")
    parser.add_argument("--hol4", type=Path, help="logging-kernel Holmake; also check handwritten theorems and refinements")
    args = parser.parse_args()
    if args.native_only and (args.write_manifests or args.mutations or args.hol4):
        parser.error("native fixtures cannot update proof manifests, check mutations or run HOL4")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    compiler = compiler_from_arguments(args, parser, ROOT)
    summaries = []
    for profile in args.profile or ("debug", "release"):
        for suite in args.suite or SUITES:
            module, sources, roots = SUITES[suite]
            stem = f"{suite}-{profile}"
            base = [str(compiler), "--borrow-check=on", "--validation-cache=off", f"--profile={profile}",
                    "--target=arm64-macos", "--module-name", module, "-I", str(ROOT / "src")]
            source_paths = [str(ROOT / source) for source in sources]
            log = output / f"{stem}.log"
            if args.native_only:
                command = base + ["--test"] + source_paths + [str(ROOT / "verification/tests" / f"{suite}.yugo")]
                if execute(command, log, timeout=NATIVE_TIMEOUT_SECONDS):
                    report_failure(log)
                print(f"{stem}: native fixtures passed", flush=True)
                continue

            manifest = ROOT / "verification/contracts" / f"{stem}.json"
            if args.write_manifests:
                if execute(base + ["--emit-spec-manifest", "-o", str(manifest)] + source_paths, log):
                    report_failure(log)
                manifest.write_text(manifest.read_text().rstrip() + "\n")
            if not manifest.exists():
                raise RuntimeError(f"missing contract baseline: {manifest}; create and review it explicitly")
            report = output / f"{stem}.json"
            report.unlink(missing_ok=True)
            verification = ["--verify", "--verify-solver", args.solver, "--verify-manifest", str(manifest), "--verify-json"]
            # Samples check the verifier against interpreted executions. They
            # supplement the proof and never replace an unproved obligation.
            command = base + verification + ["--verify-runs", str(EXECUTION_CHECKS_PER_ROOT), "-o", str(report)] + source_paths
            if execute(command, log):
                report_failure(log, report)
            data = json.loads(report.read_text())
            functions = {function["name"]: function for function in data["functions"]}
            expected = {f"{module}.{root}" for root in roots}
            if not data["complete"] or not expected.issubset(functions) or any(f["status"] != "proved" for f in functions.values()):
                report_failure(log, report)
            for name in expected:
                if functions[name]["claim"] != "total-correctness":
                    raise RuntimeError(f"{name}: expected total correctness")
            obligations = sum(len(f["obligations"]) for f in functions.values())
            runs = sum(f.get("runs", {}).get("passed", 0) for f in functions.values())
            for name, function in functions.items():
                samples = function.get("runs", {})
                # A sample is inconclusive when the solver can neither confirm nor
                # refute a contract clause on the printed result. That is tolerated
                # only for the roots listed above, and never without a passing sample.
                tolerated = name in INCONCLUSIVE_SAMPLES_TOLERATED and samples.get("passed", 0) > 0
                if samples.get("failed", 0) or (samples.get("inconclusive", 0) and not tolerated):
                    report_failure(log, report)
            summaries.append({"suite": suite, "profile": profile, "roots": sorted(expected), "obligations": obligations,
                              "execution_checks": runs, "trust": data["trust"]})
            print(f"{stem}: {len(expected)} production roots proved, {obligations} obligations, {runs} execution checks", flush=True)

            if args.mutations:
                for owner, name, target, mutated_source, before, after in MUTATIONS:
                    if owner != suite:
                        continue
                    body = (ROOT / mutated_source).read_text()
                    if body.count(before) != 1:
                        raise RuntimeError(f"mutation {name}: source anchor changed; review the mutation")
                    mutation = output / f"{stem}-{name}.yugo"
                    mutation.write_text(body.replace(before, after))
                    mutated_paths = [str(mutation) if source == mutated_source else str(ROOT / source) for source in sources]
                    rejected = output / f"{stem}-{name}.json"
                    mutation_log = output / f"{stem}-{name}.log"
                    command = base + verification + ["-o", str(rejected)] + mutated_paths
                    # A parse/driver failure must not reuse a previous run's
                    # counterexample and appear to detect this mutation.
                    rejected.unlink(missing_ok=True)
                    status = execute(command, mutation_log)
                    if status == 0 or not rejected.exists():
                        report_failure(mutation_log, rejected)
                    failed = json.loads(rejected.read_text())
                    target_result = next((f for f in failed["functions"] if f["name"] == f"{module}.{target}"), None)
                    # The root must not prove. It may be 'unknown' overall when another
                    # obligation of the same fault is inconclusive, but the check below
                    # still requires one decisively refuted obligation.
                    if not target_result or target_result["status"] not in ("unproven", "unknown"):
                        report_failure(mutation_log, rejected)
                    counterexamples = [goal for goal in target_result["obligations"]
                                       if goal["status"] == "unproven" and goal["kind"] != "entry-consistency"]
                    if not counterexamples:
                        report_failure(mutation_log, rejected)
                    # A satisfiable negation can still lack a serialized model when model extraction exhausts its separate budget.
                    captured = any(goal.get("model") for goal in counterexamples)
                    summaries[-1].setdefault("mutations", []).append({
                        "name": name, "target": target, "status": target_result["status"],
                        "refuted_obligations": len(counterexamples), "model_captured": captured})
                    detail = "counterexample model captured" if captured else "counterexample model unavailable"
                    print(f"  mutation {name}: rejected (unproven; {detail})", flush=True)
            if args.hol4:
                check_hol4(args, base, sources, suite, stem, output, summaries[-1])
    if not args.native_only:
        (output / "summary.json").write_text(json.dumps(summaries, indent=2) + "\n")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))

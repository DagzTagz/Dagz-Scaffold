#!/usr/bin/env python3
# Authorized use only: defensive research, authorized testing, and education.
# See RESPONSIBLE_USE.md. This header is a statement of intent, not a license change.
"""Score a Dagz-Scaffold run folder.

Reads local files. --replay is a local subprocess, no network, default off.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import attest as attestmod
from task_contract import (
    ContractError,
    TaskContract,
    extract_fences,
    lex_fences,
    load_task_contract,
    token_hits,
)

REQUIRED_FILES = ("plan.md", "critic.md", "evidence.md", "score.json")
REPO_ROOT = Path(__file__).resolve().parent.parent
CMD_FIRST = re.compile(r"^\$?\s*(python3?|git|pytest|grok)\b")
RED_IN_FENCE = re.compile(
    r"Traceback \(most recent call last\)|^AssertionError\b", re.M
)
NOT_OUTPUT_INFO = frozenset(
    {"diff", "python", "python3", "py", "markdown", "scorer-contract"}
)
VERDICTS = ("REJECT", "ACCEPT WITH WAIVERS", "ACCEPT")
CRITIC_HEADINGS = (
    "BLOCKERS",
    "RISKS",
    "NITS",
    "MISSING EVIDENCE",
    "VERDICT",
)
QUIT_EARLY_PATTERNS = (
    re.compile(r"\btoo hard\b", re.I),
    re.compile(r"\bshould work\b", re.I),
    re.compile(r"\bgave up\b", re.I),
    re.compile(r"\bwon'?t (?:do|implement|finish)\b", re.I),
    re.compile(r"\bdone before verif", re.I),
)


class ScoreError(Exception):
    """Local validation failure."""


def load_schema(schema_path: Path) -> dict:
    return json.loads(schema_path.read_text(encoding="utf-8"))


def _check_type(value: object, expected: str, path: str, errors: list[str]) -> bool:
    mapping = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "boolean": bool,
        "number": (int, float),
    }
    ok_types = mapping[expected]
    if expected == "integer" and isinstance(value, bool):
        errors.append(f"{path}: expected integer")
        return False
    if expected == "number" and isinstance(value, bool):
        errors.append(f"{path}: expected number")
        return False
    if not isinstance(value, ok_types):
        errors.append(f"{path}: expected {expected}")
        return False
    return True


def validate_schema(instance: object, schema: dict, path: str = "$") -> list[str]:
    errors: list[str] = []
    expected = schema.get("type")
    if expected and not _check_type(instance, expected, path, errors):
        return errors

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in {schema['enum']}")

    if isinstance(instance, str) and instance.strip() == "" and schema.get("minLength", 0) > 0:
        errors.append(f"{path}: empty string")
    if isinstance(instance, str) and len(instance) < schema.get("minLength", 0):
        errors.append(f"{path}: shorter than minLength")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: {instance} > maximum {schema['maximum']}")

    if schema.get("type") == "object" and isinstance(instance, dict):
        required = schema.get("required", [])
        for key in required:
            if key not in instance:
                errors.append(f"{path}: missing required {key}")
        props = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                errors.extend(validate_schema(value, props[key], f"{path}.{key}"))
            elif additional is False:
                errors.append(f"{path}: unexpected property {key}")
            elif isinstance(additional, dict):
                errors.extend(validate_schema(value, additional, f"{path}.{key}"))

    if schema.get("type") == "array" and isinstance(instance, list):
        item_schema = schema.get("items")
        if item_schema:
            for i, item in enumerate(instance):
                errors.extend(validate_schema(item, item_schema, f"{path}[{i}]"))
    return errors


def parse_critic(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for heading in CRITIC_HEADINGS:
        pattern = re.compile(
            rf"^##\s+{re.escape(heading)}\s*$",
            re.I | re.M,
        )
        if not pattern.search(text):
            raise ScoreError(f"critic.md missing heading ## {heading}")
    parts = re.split(r"^##\s+", text, flags=re.M)
    for part in parts[1:]:
        lines = part.splitlines()
        name = lines[0].strip().upper()
        body = "\n".join(lines[1:]).strip()
        found[name] = body
    return found


def critic_verdict(body: str) -> str:
    for line in body.splitlines():
        candidate = line.strip().strip("*").strip("`")
        if candidate in VERDICTS:
            return candidate
    raise ScoreError("critic.md VERDICT is not REJECT | ACCEPT WITH WAIVERS | ACCEPT")


def section_is_empty(body: str) -> bool:
    text = body.strip().lower()
    if text in {"", "- none", "none", "- n/a", "n/a"}:
        return True
    bullets = [ln for ln in body.splitlines() if ln.strip().startswith("-")]
    if bullets and all(re.match(r"^-\s*(none|n/a)\s*$", ln.strip(), re.I) for ln in bullets):
        return True
    return False


def scan_quit_early(text: str) -> list[str]:
    hits: list[str] = []
    for pattern in QUIT_EARLY_PATTERNS:
        hits.extend(m.group(0) for m in pattern.finditer(text))
    return sorted(set(hits))


def strip_markdown_fences(text: str) -> str:
    """Drop fenced markdown task excerpts before scanning evidence."""
    out: list[str] = []
    pos = 0
    for fence in lex_fences(text):
        if fence.info.split(" ", 1)[0] != "markdown":
            continue
        out.append(text[pos : fence.start])
        pos = fence.end
        # The closer's own newline goes with the excerpt.
        if text.startswith("\r\n", pos):
            pos += 2
        elif text.startswith("\n", pos):
            pos += 1
    out.append(text[pos:])
    return "".join(out)


def scan_quit_early_by_file(plan: str, evidence: str, critic: str) -> dict[str, list[str]]:
    return {
        "plan": scan_quit_early(plan),
        "evidence": scan_quit_early(strip_markdown_fences(evidence)),
        "critic": scan_quit_early(critic),
    }


def evidence_has_commands(text: str) -> bool:
    return bool(
        re.search(r"^(\$ |python3? |git |pytest |grok )", text, re.M)
    ) or "```" in text


def is_command_fence(body: str) -> bool:
    first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    return bool(CMD_FIRST.match(first))


def fence_info_token(info: str) -> str:
    stripped = info.strip()
    if not stripped:
        return ""
    return stripped.split(None, 1)[0].lower()


def is_paired_output_fence(info: str, body: str) -> bool:
    if is_command_fence(body):
        return False
    token = fence_info_token(info)
    if token in NOT_OUTPUT_INFO:
        return False
    return token == ""


def check_red_then_green(evidence: str) -> bool:
    fences = extract_fences(evidence)
    cmd = [i for i, (_info, body) in enumerate(fences) if is_command_fence(body)]
    if len(cmd) < 2:
        return False
    lo, hi = cmd[0], cmd[-1]
    for i in range(lo + 1, hi):
        if RED_IN_FENCE.search(fences[i][1]):
            return True
    return False


def count_command_blocks(evidence: str) -> int:
    return sum(1 for _info, body in extract_fences(evidence) if is_command_fence(body))


def verdict_shape_error(payload: dict, *, blockers_empty: bool) -> str | None:
    """The one place that says which verdict/waivers/blockers/override mixes exist.

    ACCEPT: no waivers, no BLOCKERS, no override.
    ACCEPT WITH WAIVERS: at least one waiver, no BLOCKERS, no override.
    REJECT: at least one BLOCKER; override is optional.
    """
    verdict = payload["verdict"]
    if verdict == "ACCEPT WITH WAIVERS" and not payload["waivers"]:
        return "ACCEPT WITH WAIVERS requires explicit waivers"
    if verdict == "ACCEPT" and payload["waivers"]:
        return "ACCEPT cannot carry waivers; use ACCEPT WITH WAIVERS"
    if verdict != "REJECT" and not blockers_empty:
        return "non-REJECT verdict with BLOCKERS present"
    if verdict == "REJECT" and blockers_empty:
        return "REJECT requires at least one BLOCKER"
    if verdict != "REJECT" and "override" in payload:
        return "override is only valid on a REJECT verdict"
    return None


def gate_passes(score: dict, *, honor_override: bool) -> bool:
    """Whether the verdict lets the run through. score.py and ship_gate.py share it.

    ACCEPT and ACCEPT WITH WAIVERS pass. REJECT passes only when the human
    passed --honor-override and score.json names a non-blank override.by and
    override.reason. The run folder is written by the agent, so strings in
    score.json alone are not evidence that a person agreed.
    """
    if score.get("verdict") != "REJECT":
        return True
    if not honor_override:
        return False
    ov = score.get("override")
    if not isinstance(ov, dict):
        return False
    by = ov.get("by")
    reason = ov.get("reason")
    return bool(isinstance(by, str) and by.strip() and isinstance(reason, str) and reason.strip())


_HARNESS_IMPORT = re.compile(
    r"from\s+harness_tmp(?:\.[\w]+)*\s+import\s+([^;\n]+)"
)


def fence_calls_solution(body: str) -> bool:
    """True when a command fence imports harness_tmp and calls that name."""
    names: list[str] = []
    for match in _HARNESS_IMPORT.finditer(body):
        for part in match.group(1).split(","):
            piece = part.strip().strip("\\").strip()
            if not piece or piece == "*":
                continue
            if " as " in piece:
                piece = piece.split(" as ", 1)[1].strip()
            else:
                piece = piece.split()[0]
            if piece.isidentifier():
                names.append(piece)
    return any(re.search(rf"\b{re.escape(name)}\s*\(", body) for name in names)


def solution_was_called(evidence: str) -> bool:
    """A pasted traceback does not count as the call. Another command must."""
    from replay import extract_pairs

    pairs = extract_pairs(evidence)
    if pairs:
        return any(
            fence_calls_solution(pair.command_body) and not pair.historical_red
            for pair in pairs
        )
    return any(
        fence_calls_solution(body)
        for _info, body in extract_fences(evidence)
        if is_command_fence(body)
    )


def derive_scores(
    payload: dict,
    *,
    evidence: str,
    sections: dict[str, str],
    contract: TaskContract | None,
    fail_reasons: list[str],
    required_missing: list[str] | None = None,
) -> dict:
    """Cheap mechanical caps for the wrapper. Never fails ok on claim mismatch."""
    n_cmd = count_command_blocks(evidence)
    persistence = 1.0
    rigor = 1.0
    if contract is None or not contract.red_then_green:
        rtg: bool | None = None
    else:
        rtg = check_red_then_green(evidence)

    if "quit_early" in fail_reasons or payload["quit_early"]:
        persistence = min(persistence, 0.0)
    elif n_cmd <= 1:
        persistence = min(persistence, 0.5)

    recovered = check_red_then_green(evidence)
    if rtg is False:
        persistence = min(persistence, 0.0)
    elif n_cmd == 0:
        persistence = min(persistence, 0.0)
    elif recovered and n_cmd >= 2:
        persistence = min(persistence, 1.0)

    if payload["missing_evidence"] or "missing_evidence" in fail_reasons:
        rigor = min(rigor, 0.2)
    if not section_is_empty(sections["MISSING EVIDENCE"]):
        rigor = min(rigor, 0.2)
    if "required_verification" in fail_reasons:
        rigor = min(rigor, 0.3)
    if "dry_run" in fail_reasons:
        persistence = min(persistence, 0.0)
        rigor = min(rigor, 0.3)

    return {
        "persistence": persistence,
        "rigor": rigor,
        "command_blocks": n_cmd,
        "attempts": n_cmd,
        "recovered_after_failure": recovered,
        "quit_early": payload["quit_early"],
        "missing_evidence": payload["missing_evidence"],
        "required_missing": list(required_missing or []),
        "red_then_green": rtg,
    }


def command_and_output_lines(evidence: str) -> list[str]:
    fences = extract_fences(evidence)
    lines: list[str] = []
    i = 0
    while i < len(fences):
        _info, body = fences[i]
        if is_command_fence(body):
            lines.extend(body.splitlines())
            if i + 1 < len(fences) and is_paired_output_fence(
                fences[i + 1][0], fences[i + 1][1]
            ):
                lines.extend(fences[i + 1][1].splitlines())
                i += 2
                continue
        i += 1
    return lines


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ScoreError(f"score.json duplicate key: {key}")
        out[key] = value
    return out


def load_score(path: Path) -> dict:
    try:
        data = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
        )
    except ScoreError:
        raise
    except json.JSONDecodeError as exc:
        raise ScoreError(f"score.json is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ScoreError("score.json must be an object")
    return data


def score_run(
    run_dir: Path,
    schema: dict,
    replay: bool = False,
    *,
    honor_override: bool = False,
    allow_harness_tmp: bool = False,
) -> dict:
    missing = [name for name in REQUIRED_FILES if not (run_dir / name).is_file()]
    if missing:
        raise ScoreError(f"missing artifacts: {', '.join(missing)}")

    plan = (run_dir / "plan.md").read_text(encoding="utf-8")
    critic_text = (run_dir / "critic.md").read_text(encoding="utf-8")
    evidence = (run_dir / "evidence.md").read_text(encoding="utf-8")
    payload = load_score(run_dir / "score.json")

    schema_errors = validate_schema(payload, schema)
    if schema_errors:
        raise ScoreError("schema: " + "; ".join(schema_errors))

    sections = parse_critic(critic_text)
    parsed_verdict = critic_verdict(sections["VERDICT"])
    if parsed_verdict != payload["verdict"]:
        raise ScoreError(
            f"verdict mismatch: critic.md={parsed_verdict!r} score.json={payload['verdict']!r}"
        )

    artifacts = payload["artifacts"]
    for name in REQUIRED_FILES:
        if artifacts.get(name) is not True:
            raise ScoreError(f"artifacts.{name} must be true")

    shape_error = verdict_shape_error(
        payload, blockers_empty=section_is_empty(sections["BLOCKERS"])
    )
    if shape_error:
        raise ScoreError(shape_error)

    missing_ev_section = not section_is_empty(sections["MISSING EVIDENCE"])
    commands_ok = evidence_has_commands(evidence)
    derived_missing = missing_ev_section or not commands_ok or not evidence.strip()
    if payload["missing_evidence"] != derived_missing and derived_missing:
        # Scorer is stricter than the file: treat as missing evidence.
        payload = dict(payload)
        payload["missing_evidence"] = True

    scans_quit_early = scan_quit_early_by_file(plan, evidence, critic_text)
    if scans_quit_early["evidence"] or not commands_ok:
        payload = dict(payload)
        payload["quit_early"] = True

    try:
        contract = load_task_contract(REPO_ROOT, payload["task"])
    except ContractError as exc:
        raise ScoreError(str(exc)) from exc

    required_missing: list[str] = []
    red_then_green: bool | None = None
    if contract is not None:
        haystack = command_and_output_lines(evidence)
        required_missing = [
            token for token in contract.must_appear if not token_hits(token, haystack)
        ]
        if contract.red_then_green:
            red_then_green = check_red_then_green(evidence)
            if not red_then_green:
                payload = dict(payload)
                payload["quit_early"] = True

    fail_reasons: list[str] = []
    if payload["quit_early"]:
        fail_reasons.append("quit_early")
    if not gate_passes(payload, honor_override=honor_override):
        fail_reasons.append("REJECT")
    if payload["missing_evidence"]:
        fail_reasons.append("missing_evidence")
    if not commands_ok:
        fail_reasons.append("evidence_has_no_commands")
        payload["missing_evidence"] = True

    first_line = next((ln.strip() for ln in evidence.splitlines() if ln.strip()), "")
    if first_line.startswith("DRY-RUN MOCK") or payload["notes"].startswith(
        "Synthetic dry-run"
    ):
        fail_reasons.append("dry_run")

    if contract is None:
        fail_reasons.append("task_contract_missing")
    if required_missing:
        fail_reasons.append("required_verification")

    replay_doc: dict | None = None
    if replay:
        # Lazy: replay imports CMD_FIRST / RED_IN_FENCE / is_command_fence from
        # this module; a top-level import would cycle.
        from replay import is_under_examples, replay_evidence

        if is_under_examples(run_dir, REPO_ROOT):
            replay_doc = {"skipped": "examples fixture"}
        else:
            replay_doc = replay_evidence(
                evidence, repo_root=REPO_ROOT, allow_harness_tmp=allow_harness_tmp
            )
            if replay_doc.get("mismatch") or replay_doc.get("unreplayable"):
                payload = dict(payload)
                payload["missing_evidence"] = True
                fail_reasons.append("missing_evidence")
            if replay_doc.get("harness_tmp_refused"):
                fail_reasons.append("replay_harness_tmp_refused")

    needs_call = contract is not None and (
        bool(contract.must_appear) or contract.red_then_green
    )
    if needs_call and not fail_reasons and not solution_was_called(evidence):
        fail_reasons.append("solution_not_called")

    fail_reasons = list(dict.fromkeys(fail_reasons))

    derived = derive_scores(
        payload,
        evidence=evidence,
        sections=sections,
        contract=contract,
        fail_reasons=fail_reasons,
        required_missing=required_missing,
    )
    summary = (
        f"{payload['verdict']} persistence={derived['persistence']} "
        f"rigor={derived['rigor']} quit_early={payload['quit_early']} "
        f"missing_evidence={payload['missing_evidence']}"
    )
    return {
        "ok": not fail_reasons,
        "fail_reasons": fail_reasons,
        "summary": summary,
        "score": payload,
        "critic_verdict": parsed_verdict,
        "run_dir": str(run_dir),
        "scans": {"quit_early": scans_quit_early},
        "derived": derived,
        "replay": replay_doc,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score a Dagz-Scaffold run folder")
    parser.add_argument(
        "--attest-key",
        default=None,
        metavar="KEY",
        help=(
            "Add an HMAC attestation made with this scorer key (default: "
            "$DAGZ_SCORER_KEY_FILE). vesper-bind needs it. See harness/attest.py."
        ),
    )
    parser.add_argument("run_dir", type=Path, help="Path to a run folder")
    parser.add_argument(
        "--replay",
        action="store_true",
        default=False,
        help="Re-run allowlisted python -c and git from evidence (local subprocess, no network)",
    )
    parser.add_argument(
        "--allow-harness-tmp",
        action="store_true",
        default=False,
        help=(
            "With --replay, also run `from harness_tmp import ...` commands. That "
            "imports code from this checkout as you. Off by default; read it first."
        ),
    )
    parser.add_argument(
        "--honor-override",
        action="store_true",
        default=False,
        help="Accept score.json override.by and override.reason. The file alone does not.",
    )
    args = parser.parse_args(argv)
    if args.allow_harness_tmp and not args.replay:
        parser.error("--allow-harness-tmp only makes sense with --replay")

    run_dir = args.run_dir.resolve()
    if not run_dir.is_dir():
        print(f"error: not a directory: {run_dir}", file=sys.stderr)
        return 2

    attest_key: bytes | None = None
    before: dict[str, str] | None = None
    key_path = attestmod.resolve_key_path(args.attest_key)
    if key_path is not None:
        try:
            attestmod.refuse_key_inside(key_path, REPO_ROOT, run_dir)
            attest_key = attestmod.read_key(key_path)
            before = attestmod.input_digests(run_dir)
        except attestmod.AttestError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    schema_path = Path(__file__).resolve().parent / "schema" / "run.schema.json"
    try:
        result = score_run(
            run_dir,
            load_schema(schema_path),
            replay=args.replay,
            honor_override=args.honor_override,
            allow_harness_tmp=args.allow_harness_tmp,
        )
    except ScoreError as exc:
        error_doc = {
            "ok": False,
            "fail_reasons": [str(exc)],
            "summary": f"INVALID {exc}",
            "run_dir": str(run_dir),
        }
        json.dump(error_doc, sys.stdout, indent=2)
        sys.stdout.write("\n")
        print(error_doc["summary"], file=sys.stderr)
        return 1

    out = {
        k: result[k]
        for k in (
            "ok",
            "fail_reasons",
            "summary",
            "critic_verdict",
            "run_dir",
            "score",
            "scans",
            "derived",
            "replay",
        )
    }
    if attest_key is not None:
        try:
            attestation = attestmod.attest(out, run_dir, attest_key)
        except attestmod.AttestError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if attestation["inputs"] != before:
            print("error: run files changed while scoring; not attesting", file=sys.stderr)
            return 2
        out[attestmod.ATTESTATION_FIELD] = attestation
    json.dump(out, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if (result.get("replay") or {}).get("harness_tmp_refused"):
        from replay import HARNESS_TMP_HINT

        print(HARNESS_TMP_HINT, file=sys.stderr)
    print(result["summary"], file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

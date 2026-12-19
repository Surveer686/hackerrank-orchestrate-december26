"""Build the three December upload files at the repository root.

    python package_submission.py              # code.zip + agent-trace.zip + chat_transcript.zip, then verify
    python package_submission.py --traces     # only refresh agent-trace.zip and chat_transcript.zip

output.csv is not touched: it is produced only by `python code/main.py`.

What it does (SUBMISSION.md and agent_trace_instructions.md):
- code.zip: stages `code/` in a fresh `submission-stage/` without caches, run artifacts, bytecode, `.env`,
  or traces of non-scored cases; adds README.md at the root; zips the staged files (no nested archive).
- agent-trace.zip: copies this checkout's Claude Code sessions (JSONL plus subagent files) into
  `agent-trace/claude-code/`, redacting e-mail addresses (other than no-reply/example ones) and API keys.
- chat_transcript.zip: `log.txt` and `agent-trace.zip` at the root.
- Verifies: archive listings and integrity, no secrets in any archive, required files present, and a fresh
  offline sample run from the extracted code.zip that scores 1.000 against the worked sample plans.
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CODE = ROOT / "code"
STAGE = ROOT / "submission-stage"
TRACE_DIR = ROOT / "agent-trace"
EXCLUDE_DIRS = {".cache", "runs", "__pycache__", ".pytest_cache", ".venv", "venv"}
EXCLUDE_FILES = {".env"}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
EMAIL_KEEP = ("@anthropic.com", "@example.com")  # attribution and placeholder addresses
KEY_PATTERNS = [re.compile(p) for p in (r"AIza[0-9A-Za-z_\-]{30,}", r"sk-ant-[0-9A-Za-z_\-]{20,}",
                                         r"-----BEGIN [A-Z ]*PRIVATE KEY-----")]


def secrets() -> list[str]:
    """Values that must never appear in an archive: .env values and the git e-mail address."""
    vals = []
    for env in (ROOT / ".env", CODE / ".env"):
        if env.exists():
            for line in env.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    v = line.split("=", 1)[1].strip().strip("'\"")
                    if len(v) >= 12:
                        vals.append(v)
    try:
        email = subprocess.run(["git", "config", "user.email"], capture_output=True, text=True, cwd=ROOT).stdout.strip()
        if email:
            vals.append(email)
    except OSError:
        pass
    return vals


def scan_bytes(data: bytes, vals: list[str]) -> list[str]:
    text = data.decode("utf-8", errors="ignore")
    hits = [f"value #{i}" for i, v in enumerate(vals) if v in text]
    hits += [p.pattern for p in KEY_PATTERNS if p.search(text)]
    hits += ["personal e-mail address" for m in EMAIL.findall(text) if not m.endswith(EMAIL_KEEP)][:1]
    return hits


def zip_dir(src: Path, dest: Path, arc_prefix: str = "") -> None:
    if dest.exists():
        dest.unlink()
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(src.rglob("*")):
            if p.is_file():
                z.write(p, (arc_prefix + p.relative_to(src).as_posix()))


# ------------------------------------------------------------------ code.zip
def build_code_zip(vals) -> None:
    scored = {r["case_id"] for r in csv.DictReader(open(ROOT / "dataset" / "marketing_requests.csv", encoding="utf-8"))}
    if STAGE.exists():
        shutil.rmtree(STAGE)
    dest_code = STAGE / "code"
    for p in sorted(CODE.rglob("*")):
        rel = p.relative_to(CODE)
        if any(part in EXCLUDE_DIRS for part in rel.parts) or p.name in EXCLUDE_FILES or p.suffix == ".pyc":
            continue
        if rel.parts[0] == "traces" and p.is_file() and p.stem not in scored:
            continue  # only the scored agent traces
        if p.is_file():
            (dest_code / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest_code / rel)
    shutil.copy2(CODE / "README.md", STAGE / "README.md")
    n_traces = len(list((dest_code / "traces").glob("*.json")))
    assert n_traces == len(scored), f"{n_traces} traces staged for {len(scored)} scored cases"
    for p in STAGE.rglob("*"):
        if p.is_file() and (hits := scan_bytes(p.read_bytes(), vals)):
            sys.exit(f"STOP: possible secret in staged {p.relative_to(STAGE)}: {hits}")
    zip_dir(STAGE, ROOT / "code.zip")
    print(f"code.zip: {sum(1 for _ in STAGE.rglob('*') if _.is_file())} files ({n_traces} scored traces)")


# ------------------------------------------------------------------ agent-trace.zip
def project_history_dir() -> Path:
    base = Path(os.environ.get("USERPROFILE") or Path.home()) / ".claude" / "projects"
    name = re.sub(r"[^A-Za-z0-9]", "-", str(ROOT))
    cand = base / name
    if not cand.exists():
        sys.exit(f"Claude Code history not found at {cand}")
    return cand


def build_traces(vals) -> None:
    src = project_history_dir()
    if TRACE_DIR.exists():
        shutil.rmtree(TRACE_DIR)
    dest = TRACE_DIR / "claude-code"
    dest.mkdir(parents=True)
    redactions = 0
    sessions = sorted(src.glob("*.jsonl"))
    for jl in sessions:
        items = [(jl, dest / jl.name)]
        sub = src / jl.stem
        if sub.is_dir():  # subagent transcripts and saved tool results of that session
            items += [(p, dest / jl.stem / p.relative_to(sub)) for p in sub.rglob("*") if p.is_file()]
        for s, d in items:
            d.parent.mkdir(parents=True, exist_ok=True)
            text = s.read_bytes().decode("utf-8", errors="replace")
            for v in vals:
                if v in text:
                    redactions += text.count(v)
                    text = text.replace(v, "[REDACTED]")
            for pat in KEY_PATTERNS:
                text, n = pat.subn("[REDACTED-KEY]", text)
                redactions += n
            text, n = EMAIL.subn(lambda m: m.group(0) if m.group(0).endswith(EMAIL_KEEP) else "[REDACTED-EMAIL]", text)
            redactions += sum(1 for m in EMAIL.findall(s.read_bytes().decode("utf-8", "replace"))
                              if not m.endswith(EMAIL_KEEP))
            d.write_text(text, encoding="utf-8", newline="")
    zip_dir(TRACE_DIR, ROOT / "agent-trace.zip", "agent-trace/")
    print(f"agent-trace.zip: {len(sessions)} session(s) from {src.name}, {redactions} redaction(s)")


def build_chat_zip() -> None:
    out = ROOT / "chat_transcript.zip"
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(ROOT / "log.txt", "log.txt")
        z.write(ROOT / "agent-trace.zip", "agent-trace.zip")
    print("chat_transcript.zip: log.txt + agent-trace.zip")


# ------------------------------------------------------------------ verification
def verify(vals, full: bool) -> None:
    problems = []
    for name in (["code.zip"] if full else []) + ["agent-trace.zip", "chat_transcript.zip"]:
        with zipfile.ZipFile(ROOT / name) as z:
            if (bad := z.testzip()) is not None:
                problems.append(f"{name}: corrupt member {bad}")
            names = z.namelist()
            if any(n.lower().endswith(".zip") for n in names) and name == "code.zip":
                problems.append("code.zip contains a nested archive")
            for n in names:
                if (hits := scan_bytes(z.read(n), vals)) and not n.endswith(".zip"):
                    problems.append(f"{name}:{n} contains {hits}")
            if name == "chat_transcript.zip" and sorted(names) != ["agent-trace.zip", "log.txt"]:
                problems.append(f"chat_transcript.zip root is {names}")
            if name == "code.zip":
                need = ["README.md", "code/main.py", "code/requirements.txt", "code/config.example.env",
                        "code/evaluation/evaluation.md", "code/evaluation/usage_report.md", "code/evaluation/main.py"]
                problems += [f"code.zip missing {n}" for n in need if n not in names]
                if any(n.startswith("code/.cache") or n.endswith(".env") and "example" not in n for n in names):
                    problems.append("code.zip contains cache or .env")
    if full:
        problems += smoke_test()
    if problems:
        print("PROBLEMS:")
        for p in problems:
            print("  -", p)
        sys.exit(1)
    print("verified: archives open, no secrets found, required files present" + (", sample smoke test passed" if full else ""))


def smoke_test() -> list[str]:
    """Extract code.zip beside a copy of the dataset tables and run the samples offline."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        with zipfile.ZipFile(ROOT / "code.zip") as z:
            z.extractall(tmp)
        shutil.copytree(ROOT / "dataset", tmp / "dataset", ignore=shutil.ignore_patterns("media"))
        env = {**os.environ, "CAMPAIGN_AGENT_OFFLINE": "1", "PYTHONIOENCODING": "utf-8"}
        r = subprocess.run([sys.executable, "code/main.py", "--set", "sample"], cwd=tmp, env=env,
                           capture_output=True, text=True)
        if r.returncode:
            return [f"extracted sample run failed: {r.stderr[-400:]}"]
        r = subprocess.run([sys.executable, "code/evaluation/compare_samples.py"], cwd=tmp, env=env,
                           capture_output=True, text=True)
        mean = [l for l in r.stdout.splitlines() if l.startswith("MEAN")]
        if r.returncode or not mean:
            return [f"extracted sample scoring failed: {r.stderr[-400:]}"]
        vals = mean[0].split()[1:6]
        if any(float(v) < 1.0 for v in vals):
            return [f"extracted sample run scores {mean[0]}"]
        print("smoke test (extracted code.zip, offline samples):", mean[0])
    return []


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--traces", action="store_true", help="only rebuild agent-trace.zip and chat_transcript.zip")
    args = ap.parse_args()
    vals = secrets()
    if not args.traces:
        build_code_zip(vals)
    build_traces(vals)
    build_chat_zip()
    verify(vals, full=not args.traces)


if __name__ == "__main__":
    main()

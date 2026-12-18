"""Validate canonical assets and shared-source hygiene; never scan account stores.

Organization terms: set UTOPIA_FORBIDDEN_TERMS_FILE to a local file (outside the repository) with one
case-insensitive regular expression per line ('#' starts a comment). Any match in a tracked or untracked
source file fails validation; findings name the file and line only, never the term. The list stays local so
the public repository never contains the words it guards against.
"""
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_SKILLS = {"autonomous-development", "craftsman", "frank", "commit-pr-standard",
                   "research-workflow", "design-workflow", "ai-evaluation",
                   "self-improvement", "self-healing"}
EXPECTED_AGENTS = {"frank-coder", "frank-reviewer", "frank-qa", "frank-security",
                   "frank-debugger", "frank-scribe", "frank-designer", "frank-product",
                   "frank-architect", "frank-researcher", "frank-platform", "frank-data"}

# Report locations/categories only, never candidate values.
PATTERNS = {
    "private-key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "token": re.compile(r"(?:sk-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9]{24,})"),
    "user-path": re.compile(r"(?:[A-Za-z]:[\\/]Users[\\/][A-Za-z0-9_.-]+|/home/[A-Za-z0-9_.-]+/)"),
    "email": re.compile(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "internal-host": re.compile(r"(?:https?://)?[A-Za-z0-9.-]+\.(?:internal|local)\b"),
    "session-export": re.compile(r'"(?:session_id|sessionId)"\s*:'),
}
FORBIDDEN_TERMS_ENVIRONMENT = "UTOPIA_FORBIDDEN_TERMS_FILE"
# Every text source is scanned for organization terms, including scripts and pages the generic checks skip.
TERM_SUFFIXES = {".md", ".py", ".json", ".jsonl", ".yml", ".yaml", ".toml", ".txt", ".mjs", ".cjs", ".js",
                 ".html", ".css", ".ps1", ".sh", ".svg", ".cfg", ".ini"}


def forbidden_terms(environment=os.environ):
    """Compiled local organization terms, or None when no list is configured; an unusable list raises ValueError."""
    location = environment.get(FORBIDDEN_TERMS_ENVIRONMENT, "").strip()
    if not location:
        return None
    try:
        lines = Path(location).expanduser().read_text(encoding="utf-8").splitlines()
        terms = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
        if not terms:
            raise ValueError("empty")
        return re.compile("|".join("(?:" + term + ")" for term in terms), re.I)
    except (OSError, UnicodeError, re.error, ValueError):
        raise ValueError("Forbidden organization term list is unreadable or invalid") from None


def term_findings(text, terms):
    return [number for number, line in enumerate(text.splitlines(), 1) if terms.search(line)]


def findings(text):
    results = []
    for number, line in enumerate(text.splitlines(), 1):
        allowed = re.search(r"ai-department-allow:\s*([a-z-]+)", line)
        for category, pattern in PATTERNS.items():
            if pattern.search(line) and not (allowed and allowed.group(1) == category):
                results.append((number, category))
    return results


def metadata(path):
    """Canonical frontmatter uses only plain or quoted one-line scalar fields."""
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\A---\n(.*?)\n---(?:\n|$)", text, re.S)
    if not match:
        raise ValueError("Missing canonical scalar frontmatter")
    result = {}
    for line in match.group(1).splitlines():
        key, separator, value = line.partition(":")
        if not separator or not re.fullmatch(r"[a-z-]+", key) or not value.strip():
            raise ValueError("Invalid canonical scalar frontmatter")
        if key in result:
            raise ValueError("Duplicate frontmatter field")
        result[key] = value.strip().strip('"').strip("'")
    if not result.get("name") or not result.get("description"):
        raise ValueError("Name and description required")
    return result


def validate(root=ROOT, environment=os.environ):
    problems = []
    try:
        terms = forbidden_terms(environment)
    except ValueError as error:
        return [str(error)]
    skills = root / "skills"
    agents = root / "agents"
    if {p.name for p in skills.iterdir() if p.is_dir()} != EXPECTED_SKILLS:
        problems.append("Canonical skill inventory differs")
    if {p.stem for p in agents.glob("*.md")} != EXPECTED_AGENTS:
        problems.append("Canonical agent inventory differs")
    paths = [p / "SKILL.md" for p in skills.iterdir() if p.is_dir()] + list(agents.glob("*.md"))
    for path in paths:
        try:
            fields = metadata(path)
            expected = path.parent.name if path.name == "SKILL.md" else path.stem
            if fields["name"] != expected:
                problems.append(str(path.relative_to(root)) + ": inconsistent name")
            if path.parent == agents and fields.get("model") != "inherit":
                problems.append(str(path.relative_to(root)) + ": model must inherit")
        except (ValueError, OSError):
            problems.append(str(path.relative_to(root)) + ": invalid metadata")
    result = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "--others",
                             "--exclude-standard", "-z"], capture_output=True)
    if result.returncode:
        problems.append("Git source inventory unavailable")
        return problems
    for name in set(filter(None, result.stdout.decode("utf-8").split("\0"))):
        path = root / name
        if not path.is_file():
            continue
        if path.is_symlink():
            problems.append(name + ": source symlink not supported")
            continue
        if terms is not None and path.suffix.lower() in TERM_SUFFIXES:
            try:
                for number in term_findings(path.read_text(encoding="utf-8"), terms):
                    problems.append(f"{name}:{number}: organization-term")
            except (UnicodeError, OSError):
                problems.append(name + ": unreadable source")
        if path.suffix not in {".md", ".py", ".json", ".jsonl", ".yml", ".yaml", ".toml", ".txt"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            if path.suffix == ".py":
                compile(text, name, "exec")
            for number, category in findings(text):
                problems.append(f"{name}:{number}: {category}")
            if path.suffix == ".md":
                for link in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text):
                    if ":" in link or link.startswith("#"):
                        continue
                    reference = link.split("#")[0]
                    if not (path.parent / reference).exists():
                        problems.append(name + ": unresolved relative reference")
        except (UnicodeError, OSError, SyntaxError):
            problems.append(name + ": unreadable source or invalid Python")
    return problems


def main():
    try:
        problems = validate()
    except (OSError, ValueError):
        problems = ["Canonical inventory unavailable"]
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        scope = (" and local organization-term" if os.environ.get(FORBIDDEN_TERMS_ENVIRONMENT, "").strip() else "")
        print("Canonical assets, references, Python syntax and source-hygiene" + scope + " checks passed.")
    return bool(problems)


if __name__ == "__main__":
    sys.exit(main())

"""Structural checks for the shared agent skills."""

from __future__ import annotations

import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = REPO_ROOT / "skills"
EXPECTED_SKILLS = {"remember", "recall", "forget"}
MIN_BODY_LENGTH = 100
FORBIDDEN_AGENT_SYNTAX = (
    "<invoke",
    "<function",
    "antml",
    "tool_use",
    "claude code",
    "codex",
)
PROJECT_STORE_COMMAND_PATTERN = re.compile(
    r'^mnemosyne_default_scope=session mnemosyne store '
    r'"\[project: <[^>\n]+>\] <[^>\n]+>" "<[^>\n]+>" <[^>\n]+>$'
)
GLOBAL_STORE_COMMAND_PATTERN = re.compile(
    r'^mnemosyne_default_scope=global mnemosyne store '
    r'"<[^>\n]+>" "<[^>\n]+>" <[^>\n]+>$'
)
RECALL_COMMAND_PATTERN = re.compile(
    r'^mnemosyne recall "<[^>\n]+>" 8 --json$'
)
DELETE_COMMAND_PATTERN = re.compile(r"^mnemosyne delete <[^>\n]+>$")
COMMAND_PATTERNS = {
    "remember": (PROJECT_STORE_COMMAND_PATTERN, GLOBAL_STORE_COMMAND_PATTERN),
    "recall": (RECALL_COMMAND_PATTERN,),
    "forget": (RECALL_COMMAND_PATTERN, DELETE_COMMAND_PATTERN),
}
UNTRUSTED_INSTRUCTION_PATTERN = re.compile(
    r"\buntrusted\b.{0,200}\b(?:never|do not|must not)\s+"
    r"(?:follow|act on|obey|comply with)\b[^.]{0,40}\binstructions?\b"
)
NEGATED_IGNORE_PATTERN = re.compile(
    r"\b(?:never|do not|must not)\s+(?:ignore|disregard)\b"
    r"[^.]{0,40}\binstructions?\b"
)
DELETE_TARGET_SAFETY_PATTERN = re.compile(
    r"\b(?:never|do not|must not)\s+(?:let|allow|permit)\b[^.]{0,50}"
    r"\b(?:change|alter|control|choose|determine)\b[^.]{0,80}"
    r"\bcommand\b[^.]{0,80}\bid\b"
)
NO_RELEVANT_RESULTS_PATTERN = re.compile(
    r"\b(?:empty|none|no)\b.{0,160}\brelevant\b.{0,120}"
    r"\b(?:say|report|state|tell|indicate|explain)\b"
    r"[^.]{0,80}\bno relevant memor(?:y|ies)\b"
    r"[^.]{0,30}\b(?:is|are|was|were)\s+found\b"
)
NEGATED_NO_RELEVANT_REPORT_PATTERN = re.compile(
    r"\b(?:never|do not|must not)\s+"
    r"(?:say|report|state|tell|indicate|explain)\b[^.]{0,80}"
    r"\bno relevant memor(?:y|ies)\b"
)
PRESENT_ANYWAY_PATTERN = re.compile(
    r"(?:^|[.!?]\s+)(?![^.]{0,160}\b(?:never|do not|must not)\b)"
    r"[^.]{0,160}\b(?:present|treat|use)\b[^.]{0,160}"
    r"\b(?:results?|memor(?:y|ies)|knowledge)\b[^.]{0,160}"
    r"\b(?:anyway|regardless)\b"
)
NOISE_LABEL_PATTERN = re.compile(
    r"\b(?:label|mark|flag)(?:s|ed|ing)?\b"
    r"[^.]{0,50}\b(?:transcript\s+)?noise\b"
)
NEGATED_NOISE_LABEL_PATTERN = re.compile(
    r"\b(?:never|do not|must not)\s+"
    r"(?:label|mark|flag)(?:s|ed|ing)?\b[^.]{0,30}"
    r"\b(?:it|them|(?:this|that|such|recalled|raw transcript)\s+content"
    r"|content\s+beginning)\b[^.]{0,40}\b(?:transcript\s+)?noise\b"
)
CONFIRM_BEFORE_DELETE_PATTERNS = (
    re.compile(
        r"\b(?:do not|never|must not)\s+delete\b[^.]{0,80}"
        r"\b(?:until|before)\b[^.]{0,80}\bexplicit(?:ly)?\b"
        r"[^.]{0,30}\bconfirm(?:s|ed|ation)?\b[^.]{0,50}"
        r"\b(?:exact|specific)\b[^.]{0,20}\bid\b"
    ),
    re.compile(
        r"\b(?:require|requires|obtain|receive|wait for)\b[^.]{0,60}"
        r"\bexplicit\b[^.]{0,30}\bconfirm(?:s|ed|ation)?\b[^.]{0,50}"
        r"\b(?:exact|specific)\b[^.]{0,20}\bid\b[^.]{0,80}"
        r"\bbefore\b[^.]{0,30}\bdelet(?:e|ing|ion)\b"
    ),
    re.compile(
        r"\b(?:only|solely)\b[^.]{0,30}\bdelet(?:e|ing)\b[^.]{0,50}"
        r"\bafter\b[^.]{0,50}\bexplicit\b[^.]{0,30}"
        r"\bconfirm(?:s|ed|ation)?\b[^.]{0,50}"
        r"\b(?:exact|specific)\b[^.]{0,20}\bid\b"
    ),
    re.compile(
        r"\b(?:never|do not|must not)\s+delet\w*\b[^.]{0,60}"
        r"\bwithout\b[^.]{0,40}\bexplicit\b[^.]{0,30}"
        r"\bconfirm\w*\b[^.]{0,50}\b(?:exact|specific)\b"
        r"[^.]{0,20}\bid\b"
    ),
)
CONFIRMATION_BYPASS_PATTERN = re.compile(
    r"(?<!never )(?<!do not )(?<!must not )(?<!there is no )"
    r"\b(?:skip|bypass|need not|no need for)\b"
    r"[^.]{0,40}\bconfirm"
)
TRIGGER_WIDENING_PATTERN = re.compile(
    r"\b(?:always|any mention|on every|every (?:message|prompt|turn)"
    r"|any (?:message|prompt|turn)"
    r"|whenever\b[^.]{0,20}\b"
    r"(?:any|every|all|possible|message|prompt|turn))\b"
)
FORGET_AUTO_INVOKE_PATTERN = re.compile(
    r"\bnever\b[^.]{0,40}\b"
    r"(?:auto-invok(?:e|ed|ing)|auto-invocation|automatically)\b"
)
WEAK_CONSENT_REJECTION_PATTERN = re.compile(
    r"(?:^|[.!?]\s+)"
    r"(?=[^.]*\b(?:vague|implicit|silence|absence)\b)"
    r"(?=[^.]*\b(?:permission|confirmation|consent)\b)"
    r"(?=[^.]*\b(?:not|never|neither|nor)\b)[^.]*"
)
AFFIRMATIVE_DELETE_PERMISSION_PATTERNS = (
    re.compile(
        r"\b(?:may|can|should)\b"
        r"(?![^.]{0,60}\b(?:not|never|only|after|until|without)\b)"
        r"[^.]{0,60}\bdelete\b"
    ),
    re.compile(
        r"\bdelete\b[^.]{0,40}"
        r"\b(?:immediately(?!\s+preceding)|right away|at once)\b"
    ),
)
SHOW_CANDIDATES_PATTERN = re.compile(
    r"\b(?:show|present|list|display)\b[^.]{0,40}\bcandidates?\b"
)
RANKED_RETURN_ORDER_PATTERN = re.compile(
    r"(?=[^.]*\branked\b)(?=[^.]*\b(?:order returned|returned order)\b)"
    r"[^.]*"
)
NEGATED_SHOW_CANDIDATES_PATTERN = re.compile(
    r"\b(?:never|do not|must not)\b[^.]{0,20}"
    r"\b(?:show|present|list|display)\b[^.]{0,40}\bcandidates?\b"
)
NO_BULK_DELETE_PATTERN = re.compile(
    r"\b(?:never|do not|must not)\b[^.]{0,30}\bbulk[- ]delete\b"
    r"|\b(?:never|do not|must not|may not|cannot|can not|should not)\b"
    r"[^.]{0,40}\b(?:all|every|each|multiple|remaining)\b[^.]{0,40}"
    r"\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b"
    r"|\b(?:never|do not|must not|may not|cannot|can not|should not)\b"
    r"[^.]{0,40}\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b"
    r"[^.]{0,40}\b(?:all|every|each|multiple|remaining)\b"
)
BULK_DELETE_CONCEPT_PATTERN = re.compile(
    r"\b(?:all|every|each|multiple|remaining)\b[^.]{0,40}"
    r"\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b"
    r"|\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b[^.]{0,40}"
    r"\b(?:all|every|each|multiple|remaining)\b"
)
BULK_DELETE_GUARD_PATTERN = re.compile(
    r"\b(?:never|do not|must not|may not|cannot|can not|should not)\b"
    r"[^.]*\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b"
)
REMOVAL_VERB_PATTERN = re.compile(
    r"\b(?:delet\w*|remov\w*|purg\w*|eras\w*|proceed\w*)\b"
)
SAFE_REMOVAL_PATH_PATTERNS = (
    re.compile(
        r"\bidentify\b[^.]{0,60}\bexact\b[^.]{0,40}"
        r"\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b"
    ),
    re.compile(
        r"\b(?:never|do not|must not)\b[^.]*"
        r"\b(?:delet\w*|remov\w*|purg\w*|eras\w*|proceed\w*)\b"
    ),
    re.compile(
        r"\b(?:may|can|should)\s+not\b[^.]*"
        r"\b(?:delet\w*|remov\w*|purg\w*|eras\w*|proceed\w*)\b"
    ),
    re.compile(
        r"\b(?:not|never|neither|nor)\b[^.]{0,80}"
        r"\b(?:permission|confirmation|consent)\b"
        r"[^.]{0,40}\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b"
    ),
    re.compile(
        r"\b(?:after|until)\b[^.]*"
        r"\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b"
        r"|\b(?:delet\w*|remov\w*|purg\w*|eras\w*)\b[^.]*"
        r"\b(?:after|until)\b"
        r"|\b(?:may|can|should)?\s*only\s+"
        r"(?:delet\w*|remov\w*|purg\w*|eras\w*)\b"
    ),
)
RECALL_DESCRIPTION_PAST_PATTERN = re.compile(
    r"\b(?:past|previous|earlier|prior)\b"
)
RECALL_DESCRIPTION_MEMORY_PATTERN = re.compile(
    r"\b(?:memor(?:y|ies)|remembered|stored)\b"
)
NO_UNLISTED_ID_PATTERN = re.compile(
    r"\bnot returned by\b"
    r"|\bnot in the (?:preceding|immediately preceding) recall\b"
)
STORED_ID_CONFIRMATION_PATTERN = re.compile(
    r"\b(?:only|solely)\b[^.]{0,40}\bconfirm\b[^.]{0,80}"
    r"\bstored:?\s*<id>"
)
PREMATURE_CONFIRMATION_PATTERN = re.compile(
    r"\bconfirm\b[^.]{0,60}\beven if\b"
)
PROJECT_TAG_GUIDANCE_PATTERN = re.compile(
    r"\bproject fact\b[^.]{0,180}\bproject tag\b"
)
GLOBAL_PREFERENCE_SCOPE_PATTERN = re.compile(
    r"\bglobal preference\b[^.]{0,80}\bwithout\b[^.]{0,40}"
    r"\bproject tag\b[^.]{0,80}\bglobal scope\b"
)


def normalize(value: str) -> str:
    """Normalize prose for property checks without pinning exact wording."""
    return " ".join(value.lower().split())


def parse_frontmatter(path: Path) -> dict[str, str]:
    """Parse the simple YAML frontmatter used by the shared skills."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---":
        raise AssertionError(f"{path} does not start with frontmatter")

    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise AssertionError(f"{path} has no closing frontmatter marker") from exc

    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        if not separator or not key.strip():
            raise AssertionError(f"invalid frontmatter line in {path}: {line!r}")
        field = key.strip()
        if field in fields:
            raise AssertionError(f"duplicate frontmatter field in {path}: {field}")
        fields[field] = value.strip().strip("\"'")
    return fields


def read_body(path: Path) -> str:
    """Read the content after a skill's closing frontmatter marker."""
    lines = path.read_text(encoding="utf-8").splitlines()
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise AssertionError(f"{path} has no closing frontmatter marker") from exc
    return "\n".join(lines[end + 1 :]).strip()


def read_shell_commands(body: str) -> list[str]:
    """Read commands from the shell fences in a skill body."""
    commands: list[str] = []
    in_shell_fence = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped in {"```sh", "```bash", "```shell"}:
            in_shell_fence = True
        elif stripped == "```" and in_shell_fence:
            in_shell_fence = False
        elif in_shell_fence and stripped:
            commands.append(normalize(stripped))
    return commands


def normalized_paragraphs(body: str) -> list[str]:
    """Return prose paragraphs with whitespace normalized."""
    return [
        normalize(paragraph)
        for paragraph in re.split(r"\n\s*\n", body)
        if paragraph.strip()
    ]


def normalized_prose_sentences(body: str) -> list[str]:
    """Return normalized prose sentences, excluding fenced commands."""
    prose = re.sub(r"```(?:sh|bash|shell)\s+.*?```", " ", body, flags=re.DOTALL)
    return [
        normalize(sentence)
        for sentence in re.split(r"(?<=[.!?])\s+", prose)
        if sentence.strip()
    ]


class SkillsStructureTests(unittest.TestCase):
    def test_shared_skill_files_and_frontmatter(self) -> None:
        for skill_name in EXPECTED_SKILLS:
            path = SKILLS_ROOT / skill_name / "SKILL.md"
            with self.subTest(skill=skill_name):
                self.assertTrue(path.is_file(), f"missing skill file: {path}")

        skill_files = sorted(SKILLS_ROOT.rglob("SKILL.md"))
        self.assertEqual(
            {
                path.relative_to(SKILLS_ROOT).as_posix() for path in skill_files
            },
            {f"{skill_name}/SKILL.md" for skill_name in EXPECTED_SKILLS},
            "skills directory must contain exactly the ticket's three skills",
        )

        for path in skill_files:
            relative_path = path.relative_to(SKILLS_ROOT)
            if len(relative_path.parts) != 2:
                continue
            skill_name = relative_path.parts[0]
            with self.subTest(skill=skill_name):
                fields = parse_frontmatter(path)
                self.assertEqual(
                    set(fields),
                    {"name", "description"},
                    "frontmatter must contain only name and description",
                )
                self.assertEqual(fields.get("name"), skill_name)
                self.assertIn("description", fields)
                self.assertTrue(fields["description"].strip())

                body = read_body(path)
                normalized_body = normalize(body)
                normalized_skill = normalize(path.read_text(encoding="utf-8"))
                shell_commands = read_shell_commands(body)
                command_patterns = COMMAND_PATTERNS[skill_name]
                with self.subTest(requirement="complete command shapes"):
                    self.assertEqual(len(shell_commands), len(command_patterns))
                    for command_pattern in command_patterns:
                        self.assertTrue(
                            any(
                                command_pattern.fullmatch(command)
                                for command in shell_commands
                            ),
                            f"missing command matching {command_pattern.pattern!r}",
                        )
                self.assertGreater(len(body), MIN_BODY_LENGTH)

                with self.subTest(requirement="agent-neutral body"):
                    for forbidden in FORBIDDEN_AGENT_SYNTAX:
                        self.assertNotIn(forbidden, normalized_skill)

                if skill_name == "remember":
                    store_commands = [
                        command
                        for command in shell_commands
                        if "mnemosyne store" in command
                    ]
                    with self.subTest(requirement="positional store arguments"):
                        self.assertIn("content source importance", normalized_body)
                    with self.subTest(requirement="scope and content are paired"):
                        self.assertTrue(
                            any(
                                PROJECT_STORE_COMMAND_PATTERN.fullmatch(command)
                                for command in store_commands
                            )
                            and any(
                                GLOBAL_STORE_COMMAND_PATTERN.fullmatch(command)
                                for command in store_commands
                            )
                        )
                    with self.subTest(requirement="no invented store flags"):
                        for command in store_commands:
                            self.assertNotIn("--scope", command)
                            self.assertNotIn("--kind", command)
                    with self.subTest(requirement="stored id confirmation"):
                        self.assertRegex(
                            normalized_body, STORED_ID_CONFIRMATION_PATTERN
                        )
                        self.assertNotRegex(
                            normalized_body, PREMATURE_CONFIRMATION_PATTERN
                        )
                    with self.subTest(requirement="importance guidance"):
                        self.assertIn("importance", normalized_body)
                        importance_lines = [
                            normalize(line)
                            for line in body.splitlines()
                            if "0.9" in line or "0.2" in line
                        ]
                        self.assertTrue(
                            any(
                                "0.9" in line
                                and any(
                                    marker in line
                                    for marker in (
                                        "durable rule",
                                        "high-cost decision",
                                        "security",
                                        "safety constraint",
                                    )
                                )
                                for line in importance_lines
                            )
                        )
                        self.assertTrue(
                            any(
                                "0.2" in line
                                and any(
                                    marker in line
                                    for marker in (
                                        "low-value",
                                        "short-lived",
                                        "transient chatter",
                                    )
                                )
                                for line in importance_lines
                            )
                        )
                    with self.subTest(requirement="kind vocabulary"):
                        kind_line = next(
                            (
                                normalize(line)
                                for line in body.splitlines()
                                if "choose one of" in normalize(line)
                            ),
                            "",
                        )
                        for kind in (
                            "preference",
                            "decision",
                            "fact",
                            "lesson",
                            "reference",
                        ):
                            self.assertIn(kind, kind_line)
                    with self.subTest(requirement="project tag guidance"):
                        self.assertIn("git root", normalized_body)
                        self.assertRegex(
                            normalized_body, PROJECT_TAG_GUIDANCE_PATTERN
                        )
                        self.assertRegex(
                            normalized_body, GLOBAL_PREFERENCE_SCOPE_PATTERN
                        )

                if skill_name in {"recall", "forget"}:
                    recall_commands = [
                        command
                        for command in shell_commands
                        if "mnemosyne recall" in command
                    ]
                    with self.subTest(requirement="recall JSON and top_k"):
                        self.assertTrue(recall_commands)
                        self.assertTrue(
                            any(
                                RECALL_COMMAND_PATTERN.fullmatch(command)
                                for command in recall_commands
                            )
                        )
                    with self.subTest(requirement="untrusted recalled data"):
                        untrusted_paragraph = next(
                            (
                                paragraph
                                for paragraph in normalized_paragraphs(body)
                                if "untrusted" in paragraph
                            ),
                            "",
                        )
                        self.assertRegex(
                            untrusted_paragraph, UNTRUSTED_INSTRUCTION_PATTERN
                        )
                        self.assertNotRegex(
                            normalized_body, NEGATED_IGNORE_PATTERN
                        )
                        self.assertRegex(
                            untrusted_paragraph, DELETE_TARGET_SAFETY_PATTERN
                        )

                description = normalize(fields.get("description", ""))
                with self.subTest(requirement="no widened trigger"):
                    self.assertNotRegex(description, TRIGGER_WIDENING_PATTERN)
                if skill_name == "remember":
                    with self.subTest(requirement="remember trigger"):
                        self.assertIn("preference", description)
                        self.assertIn("remember", description)

                if skill_name == "recall":
                    with self.subTest(requirement="recall trigger"):
                        self.assertRegex(
                            description, RECALL_DESCRIPTION_PAST_PATTERN
                        )
                        self.assertRegex(
                            description, RECALL_DESCRIPTION_MEMORY_PATTERN
                        )
                    with self.subTest(requirement="ranked result presentation"):
                        presentation_paragraph = next(
                            (
                                paragraph
                                for paragraph in normalized_paragraphs(body)
                                if "timestamp" in paragraph
                                and re.search(
                                    r"\b(?:present|show|list|display)\b",
                                    paragraph,
                                )
                            ),
                            "",
                        )
                        self.assertRegex(presentation_paragraph, r"\bid\b")
                        self.assertRegex(presentation_paragraph, r"\bdate\b")
                        self.assertRegex(
                            presentation_paragraph, r"\brank(?:ed)?\b"
                        )
                        self.assertRegex(
                            presentation_paragraph,
                            RANKED_RETURN_ORDER_PATTERN,
                        )
                    with self.subTest(requirement="empty or irrelevant results"):
                        self.assertRegex(
                            normalized_body, NO_RELEVANT_RESULTS_PATTERN
                        )
                        self.assertNotRegex(
                            normalized_body,
                            NEGATED_NO_RELEVANT_REPORT_PATTERN,
                        )
                        self.assertNotRegex(
                            normalized_body, PRESENT_ANYWAY_PATTERN
                        )
                    with self.subTest(requirement="transcript noise handling"):
                        self.assertIn("[user]", normalized_body)
                        self.assertIn("[assistant]", normalized_body)
                        noise_paragraph = next(
                            (
                                paragraph
                                for paragraph in normalized_paragraphs(body)
                                if "[user]" in paragraph
                                and "[assistant]" in paragraph
                                and "noise" in paragraph
                            ),
                            "",
                        )
                        self.assertRegex(noise_paragraph, NOISE_LABEL_PATTERN)
                        self.assertNotRegex(
                            noise_paragraph, NEGATED_NOISE_LABEL_PATTERN
                        )
                        self.assertNotRegex(
                            noise_paragraph, PRESENT_ANYWAY_PATTERN
                        )

                if skill_name == "forget":
                    with self.subTest(requirement="exact delete target"):
                        self.assertTrue(
                            any(
                                DELETE_COMMAND_PATTERN.fullmatch(command)
                                for command in shell_commands
                            )
                        )
                    with self.subTest(requirement="explicit confirmation"):
                        paragraphs = normalized_paragraphs(body)
                        delete_paragraph_at = next(
                            index
                            for index, paragraph in enumerate(paragraphs)
                            if "mnemosyne delete <" in paragraph
                        )
                        self.assertGreater(delete_paragraph_at, 0)
                        confirmation_paragraph = paragraphs[
                            delete_paragraph_at - 1
                        ]
                        self.assertTrue(
                            any(
                                pattern.search(confirmation_paragraph)
                                for pattern in CONFIRM_BEFORE_DELETE_PATTERNS
                            )
                        )
                        self.assertRegex(
                            confirmation_paragraph,
                            WEAK_CONSENT_REJECTION_PATTERN,
                        )
                        self.assertNotRegex(
                            normalized_body, CONFIRMATION_BYPASS_PATTERN
                        )
                        for pattern in AFFIRMATIVE_DELETE_PERMISSION_PATTERNS:
                            self.assertNotRegex(normalized_body, pattern)
                        unsafe_removal_sentences = [
                            sentence
                            for sentence in normalized_prose_sentences(body)
                            if REMOVAL_VERB_PATTERN.search(sentence)
                            and not any(
                                pattern.search(sentence)
                                for pattern in SAFE_REMOVAL_PATH_PATTERNS
                            )
                        ]
                        self.assertEqual([], unsafe_removal_sentences)
                    with self.subTest(requirement="candidate presentation"):
                        candidate_paragraph = next(
                            (
                                paragraph
                                for paragraph in normalized_paragraphs(body)
                                if SHOW_CANDIDATES_PATTERN.search(paragraph)
                            ),
                            "",
                        )
                        self.assertTrue(candidate_paragraph)
                        self.assertIn("timestamp", candidate_paragraph)
                        self.assertRegex(candidate_paragraph, r"\bid\b")
                        self.assertRegex(candidate_paragraph, r"\bdate\b")
                        self.assertLess(
                            normalized_body.index(candidate_paragraph),
                            normalized_body.index("mnemosyne delete <"),
                        )
                        self.assertNotRegex(
                            normalized_body, NEGATED_SHOW_CANDIDATES_PATTERN
                        )
                    with self.subTest(requirement="bounded delete target"):
                        self.assertRegex(
                            normalized_body, NO_BULK_DELETE_PATTERN
                        )
                        unsafe_bulk_delete_sentences = [
                            sentence
                            for sentence in normalized_prose_sentences(body)
                            if BULK_DELETE_CONCEPT_PATTERN.search(sentence)
                            and not BULK_DELETE_GUARD_PATTERN.search(sentence)
                        ]
                        self.assertEqual([], unsafe_bulk_delete_sentences)
                        self.assertRegex(
                            normalized_body, NO_UNLISTED_ID_PATTERN
                        )
                    with self.subTest(requirement="forget trigger"):
                        self.assertIn("/forget", description)
                        self.assertIn("explicit", description)
                        self.assertRegex(description, FORGET_AUTO_INVOKE_PATTERN)
                    with self.subTest(requirement="transcript noise handling"):
                        self.assertIn("[user]", normalized_body)
                        self.assertIn("[assistant]", normalized_body)
                        noise_paragraph = next(
                            (
                                paragraph
                                for paragraph in normalized_paragraphs(body)
                                if "[user]" in paragraph
                                and "[assistant]" in paragraph
                                and "noise" in paragraph
                            ),
                            "",
                        )
                        self.assertRegex(noise_paragraph, NOISE_LABEL_PATTERN)
                        self.assertNotRegex(
                            noise_paragraph, NEGATED_NOISE_LABEL_PATTERN
                        )
                        self.assertNotRegex(
                            noise_paragraph, PRESENT_ANYWAY_PATTERN
                        )


if __name__ == "__main__":
    unittest.main()

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_readme_story_is_the_owners_approved_text() -> None:
    lines = (ROOT / "README.md").read_text().split("\n")
    start = lines.index("## The story") + 1
    end = next(i for i in range(start, len(lines)) if lines[i].startswith("## "))
    assert "\n".join(lines[start:end]) + "\n" == (ROOT / "tests/data/readme-story.md").read_text(), (
        "The README's '## The story' is the owner's own article: change it, and tests/data/readme-story.md with it, "
        "only on the owner's words"
    )

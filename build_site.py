#!/usr/bin/env python3
"""ManabiGrid正本から、依存なしのローカル静的展示サイトを再生成する。"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from public_site import iter_public_files


SITE_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = SITE_ROOT / "site.config.json"
CURRICULUM_CONTRACT_PATH = SITE_ROOT / "curriculum_grid.contract.json"
EXPECTED_CURRICULUM_STATUSES = (
    "未着手", "調査済", "ドラフト", "QA済", "外部レビュー済", "人間レビュー済", "公開済",
)
EXPECTED_CURRICULUM_FAMILY_ROWS = (
    ("jhs-math", "中学", "数学", "jhs-math-", "jhs-math"),
    ("jhs-eng", "中学", "英語", "jhs-eng-", "jhs-eng"),
    ("jhs-jpn", "中学", "国語", "jhs-jpn-", "jhs-jpn"),
    ("jhs-sci", "中学", "理科", "jhs-sci-", "jhs-sci"),
    ("jhs-soc", "中学", "社会", "jhs-soc-", "jhs-soc"),
    ("hs-math", "高校", "数学", "hs-math-", "hs-math"),
    ("hs-eng", "高校", "英語", "hs-eng-", "hs-eng"),
    ("hs-jpn", "高校", "国語", "hs-jpn-", "hs-jpn"),
    ("hs-sci", "高校", "理科", "hs-sci-", "hs-sci"),
    ("hs-soc", "高校", "社会", "hs-soc-", "hs-soc"),
)

SAFE_SVG_TAGS = {
    "circle",
    "clippath",
    "defs",
    "desc",
    "ellipse",
    "g",
    "line",
    "path",
    "pattern",
    "polygon",
    "polyline",
    "rect",
    "svg",
    "text",
    "title",
    "tspan",
}
# clipPath is a passive geometry mask.  A clip-path value may only point to a
# same-document fragment, so clipping can never load another resource.
SVG_LOCAL_CLIP_PATH = re.compile(r"url\(\s*#[^\s()'\"]+\s*\)")
# Accept the original heading and the exact extension supplied for this repair.
# Further category names require review rather than a wildcard match.
CURRICULUM_MODULE_HEADING = re.compile(
    r"## 科目モジュール（単元と別枠: 診断・巻末資料(?:・発展モジュール)?）"
)
ENGLISH_PASSAGE = re.compile(
    r"(?<![A-Za-z])(?:[A-Za-z][A-Za-z'’.-]*[,:;!?]?\s+){3,}"
    r"[A-Za-z][A-Za-z'’.-]*[,:;.!?]?"
)
SVG_GUARD_MALICIOUS_SAMPLES = {
    "html-comment-breakout": '<svg xmlns="http://www.w3.org/2000/svg"><!--><meta http-equiv="refresh" content="0;URL=https://evil.example/"/>--></svg>',
    "tspan-event": '<svg xmlns="http://www.w3.org/2000/svg"><text><tspan x="1" y="2" onload="alert(1)">字</tspan></text></svg>',
    "style-import": '<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:url(https://evil.example/x)"/></svg>',
    "foreign-object": '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div/></foreignObject></svg>',
    "external-url": '<svg xmlns="http://www.w3.org/2000/svg"><pattern href="https://evil.example/p"/></svg>',
    "xml-stylesheet": '<?xml-stylesheet href="https://evil.example/x.css"?><svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>',
    "path-event": '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0" onload="alert(1)"/></svg>',
    "path-css-escape": r'<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0" fill="u\72l(https://evil.example/p.svg#p)"/></svg>',
}


def decode_css_escapes(value: str) -> str:
    """Decode CSS escapes before deciding whether an SVG value is local-only."""
    output: list[str] = []
    index = 0
    while index < len(value):
        if value[index] != "\\":
            output.append(value[index])
            index += 1
            continue
        index += 1
        if index >= len(value):
            output.append("�")
            break
        if value[index] in "\r\n\f":
            if value[index] == "\r" and index + 1 < len(value) and value[index + 1] == "\n":
                index += 1
            index += 1
            continue
        match = re.match(r"[0-9a-fA-F]{1,6}", value[index:])
        if match:
            codepoint = int(match.group(0), 16)
            output.append(chr(codepoint) if 0 < codepoint <= 0x10FFFF else "�")
            index += len(match.group(0))
            if index < len(value) and value[index] in " \t\r\n\f":
                if value[index] == "\r" and index + 1 < len(value) and value[index + 1] == "\n":
                    index += 1
                index += 1
            continue
        output.append(value[index])
        index += 1
    return "".join(output)


def normalized_css_value(value: str) -> str:
    """Remove CSS lexical disguises that can hide external URL loads."""
    decoded = decode_css_escapes(value)
    return re.sub(r"/\*.*?\*/", "", decoded, flags=re.DOTALL)


def svg_id_prefix(doc_rel: Path, asset_rel: Path, serial: int) -> str:
    """Create checkout-independent SVG ids from canonical relative paths."""
    key = f"{doc_rel.as_posix()}:{asset_rel.as_posix()}:{serial}"
    return "mg-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10] + "-"


def svg_viewbox_layout(value: str) -> tuple[bool, bool]:
    """Return (wide, compact_panoramic) from a four-number SVG viewBox."""
    try:
        _min_x, _min_y, width, height = (float(part) for part in value.split())
    except (TypeError, ValueError):
        return False, False
    if width <= 0 or height <= 0:
        return False, False
    panoramic = width / height >= 2
    return width >= 500 or panoramic, panoramic and width < 500


def validate_svg_source(svg: str, path: Path) -> None:
    """Reject active or remotely loading SVG before it reaches generated HTML."""
    if path.is_symlink():
        raise BuildError(f"{path}: symlinkのSVGは埋め込めません")
    if re.search(r"<!DOCTYPE\b|<!ENTITY\b", svg, re.IGNORECASE):
        raise BuildError(f"{path}: DOCTYPE / ENTITYを含むSVGは埋め込めません")
    # HTML closes these comments immediately; XML would hide their contents.
    if re.search(r"<!---?>", svg):
        raise BuildError(f"{path}: HTMLで早期終了するSVGコメントは使えません")
    if re.search(r"<\?(?!xml\s|xml\?>)", svg, re.IGNORECASE):
        raise BuildError(f"{path}: XML処理命令を含むSVGは埋め込めません")
    try:
        root = ET.fromstring(svg)
    except ET.ParseError as exc:
        raise BuildError(f"{path}: SVGをXMLとして解析できません: {exc}") from exc
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1].lower()
        if tag not in SAFE_SVG_TAGS:
            raise BuildError(f"{path}: 許可されていないSVG要素 <{tag}>")
        for raw_name, raw_value in element.attrib.items():
            name = raw_name.rsplit("}", 1)[-1].lower()
            value = raw_value.strip()
            if raw_name == "{http://www.w3.org/XML/1998/namespace}base":
                raise BuildError(f"{path}: SVGのxml:baseは使えません")
            if name == "style" or name.startswith("on"):
                raise BuildError(f"{path}: active SVG属性 {name} は使えません")
            if name == "href" and value and not value.startswith("#"):
                raise BuildError(f"{path}: SVGの外部参照は使えません: {value}")
            normalized_value = normalized_css_value(value)
            if re.search(r"@import|url\s*\((?!\s*#)", normalized_value, re.IGNORECASE):
                raise BuildError(f"{path}: SVGの外部CSS参照は使えません: {name}")
            if name == "clip-path" and not SVG_LOCAL_CLIP_PATH.fullmatch(normalized_value):
                raise BuildError(f"{path}: SVGのclip-pathは同じ図の中の#id参照だけ使えます: {value}")


def self_test_svg_guard() -> int:
    """Prove the SVG guard still rejects representative active content."""
    for name, payload in SVG_GUARD_MALICIOUS_SAMPLES.items():
        try:
            validate_svg_source(payload, Path(f"self-test-{name}.svg"))
        except BuildError:
            continue
        raise BuildError(f"SVG検疫self-testが悪性反例を拒否しません: {name}")
    return len(SVG_GUARD_MALICIOUS_SAMPLES)


def annotate_english_passages(rendered: str) -> str:
    """Mark four-word English text runs without changing their text."""
    parts = re.split(r"(<[^>]+>)", rendered)
    for index in range(0, len(parts), 2):
        parts[index] = ENGLISH_PASSAGE.sub(
            lambda match: f'<span lang="en">{match.group(0)}</span>',
            parts[index],
        )
    return "".join(parts)


def load_site_config() -> dict[str, str]:
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"site.config.jsonを読めません: {exc}") from exc
    required = {
        "base_url",
        "site_repository",
        "source_repository_url",
        "og_image_source",
        "og_image_output",
        "google_site_verification",
    }
    missing = sorted(required - raw.keys())
    if missing or any(not isinstance(raw.get(key), str) or not raw[key].strip() for key in required):
        raise RuntimeError("site.config.jsonの必須値が不足しています: " + ", ".join(missing))
    config = {key: str(raw[key]).strip() for key in required}
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", config["google_site_verification"]):
        raise RuntimeError("site.config.jsonのgoogle_site_verificationが不正です")
    endpoint = raw.get("rating_endpoint", "")
    if not isinstance(endpoint, str) or (
        endpoint and not re.fullmatch(
            r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]+/exec", endpoint
        )
    ):
        raise RuntimeError("site.config.jsonのrating_endpointが不正です")
    config["rating_endpoint"] = endpoint
    return config


SITE_CONFIG = load_site_config()


def discover_default_source() -> Path:
    configured = os.environ.get("MANABIGRID_SOURCE_ROOT")
    if configured:
        return Path(configured)
    candidates = [SITE_ROOT.parent / "manabigrid"]
    candidates.extend(sorted(SITE_ROOT.parent.glob("manabigrid*/manabigrid")))
    for candidate in candidates:
        if (candidate / "materials").is_dir() and (candidate / ".git").is_dir():
            return candidate
    return candidates[0]


DEFAULT_SOURCE = discover_default_source()
REPO_URL = SITE_CONFIG["source_repository_url"]
DEFAULT_BASE_URL = SITE_CONFIG["base_url"]
OG_IMAGE_SOURCE = Path(SITE_CONFIG["og_image_source"])
OG_IMAGE_OUTPUT = Path(SITE_CONFIG["og_image_output"])
ISSUE_URL = (
    "https://github.com/ManabiGrid/manabigrid/issues/new"
    "?template=error_report.yml"
)
FORM_URL = (
    "https://docs.google.com/forms/d/e/"
    "1FAIpQLSeKBOQ9EB_DGfkh7Y0LYU83w6ghkPTQfH65BSFjVVWtwEEt9Q/viewform"
)
CC_URL = "https://creativecommons.org/licenses/by/4.0/deed.ja"
TAGS = {"guide", "answer", "zatsudan", "stretch", "plus", "internal"}
TAG_LABEL = {
    "guide": "もう一歩くわしく",
    "answer": "答え・解説",
    "zatsudan": "ちょっとひと息",
    "stretch": "チャレンジ",
    "plus": "発展",
    "internal": "制作メモ",
}
SUBJECTS = {
    "jhs-math-1": ("中学1年 数学", 0),
    "jhs-eng-1": ("中学1年 英語", 1),
    "jhs-math-2": ("中学2年 数学", 2),
    "jhs-sci-2": ("中学2年 理科", 3),
    "jhs-math-3": ("中学3年 数学", 4),
    "jhs-jpn": ("中学 国語", 5),
    "jhs-soc": ("中学 社会", 6),
    "hs-math-i": ("高校 数学I", 7),
}
MATH3_ORDER: list[str] = []
SUBJECT_UNIT_ORDER: dict[str, list[str]] = {}
BUILD_CONTEXT: dict[str, str] = {
    "commit": "unknown",
    "commit_date": "unknown",
    "generated_at": "unknown",
    "generated_date": "unknown",
    "base_url": DEFAULT_BASE_URL,
    "og_image_url": urllib.parse.urljoin(DEFAULT_BASE_URL, OG_IMAGE_OUTPUT.as_posix()),
}

MATHML_PROTOTYPE_SOURCE = Path(
    "materials/jhs-math-3/jhs-math-3-similar-figures/lesson_10.md"
)
MATHML_PROTOTYPE_EXPRESSION = r"MN∥BC,\quad MN=\frac{1}{2}BC"


@dataclass(frozen=True)
class InlineMathTrial:
    trial_id: str
    source: Path
    literal: str
    expected_occurrences: int
    aria_label: str
    presentation: str


INLINE_MATH_TRIALS = (
    InlineMathTrial(
        trial_id="x-times-evaluation",
        source=Path(
            "materials/jhs-math-2/jhs-math-2-expression-calculation/lesson_01.md"
        ),
        literal="2x＋2＝2×3＋2＝8",
        expected_occurrences=1,
        aria_label="二エックスたす二は、二かける三たす二で、八",
        presentation=(
            "<mrow><mn>2</mn><mo class=\"math-invisible-times\">&#x2062;</mo>"
            "<mi>x</mi><mo>+</mo><mn>2</mn><mo>=</mo><mn>2</mn>"
            "<mo>×</mo><mn>3</mn><mo>+</mo><mn>2</mn><mo>=</mo><mn>8</mn></mrow>"
        ),
    ),
    InlineMathTrial(
        trial_id="signed-addition",
        source=Path(
            "materials/jhs-math-1/jhs-math-1-positive-negative-numbers/lesson_05.md"
        ),
        literal="(＋5)＋(−8)＝−3",
        expected_occurrences=2,
        aria_label="プラス五たすマイナス八は、マイナス三",
        presentation=(
            "<mrow><mo>(</mo><mo>+</mo><mn>5</mn><mo>)</mo><mo>+</mo>"
            "<mo>(</mo><mo>−</mo><mn>8</mn><mo>)</mo><mo>=</mo>"
            "<mo>−</mo><mn>3</mn></mrow>"
        ),
    ),
    InlineMathTrial(
        trial_id="signed-numeric-fractions",
        source=Path(
            "materials/jhs-math-1/jhs-math-1-positive-negative-numbers/lesson_05.md"
        ),
        literal="(−2/3)＋(＋1/2)",
        expected_occurrences=1,
        aria_label="マイナス三分の二たす、プラス二分の一",
        presentation=(
            "<mrow><mo>(</mo><mo>−</mo><mfrac><mn>2</mn><mn>3</mn></mfrac>"
            "<mo>)</mo><mo>+</mo><mo>(</mo><mo>+</mo>"
            "<mfrac><mn>1</mn><mn>2</mn></mfrac><mo>)</mo></mrow>"
        ),
    ),
    InlineMathTrial(
        trial_id="variable-fraction",
        source=Path(
            "materials/jhs-math-2/jhs-math-2-expression-calculation/lesson_04.md"
        ),
        literal="8xy/2x",
        expected_occurrences=1,
        aria_label="二エックス分の八エックスワイ",
        presentation=(
            "<mrow><mfrac><mrow><mn>8</mn>"
            "<mo class=\"math-invisible-times\">&#x2062;</mo><mi>x</mi>"
            "<mo class=\"math-invisible-times\">&#x2062;</mo><mi>y</mi></mrow>"
            "<mrow><mn>2</mn><mo class=\"math-invisible-times\">&#x2062;</mo>"
            "<mi>x</mi></mrow></mfrac></mrow>"
        ),
    ),
)


class BuildError(RuntimeError):
    pass


def inline_math_trials_for(source: Path) -> tuple[InlineMathTrial, ...]:
    return tuple(trial for trial in INLINE_MATH_TRIALS if trial.source == source)


def validate_inline_math_source_registry(source_root: Path) -> None:
    """Fail closed unless every approved source literal still occurs exactly as reviewed."""
    trial_ids = [trial.trial_id for trial in INLINE_MATH_TRIALS]
    sources = {trial.source for trial in INLINE_MATH_TRIALS}
    if len(trial_ids) != len(set(trial_ids)):
        raise BuildError("インラインMathML試作IDが重複しています")
    if sources != {
        Path("materials/jhs-math-1/jhs-math-1-positive-negative-numbers/lesson_05.md"),
        Path("materials/jhs-math-2/jhs-math-2-expression-calculation/lesson_01.md"),
        Path("materials/jhs-math-2/jhs-math-2-expression-calculation/lesson_04.md"),
    }:
        raise BuildError("インラインMathML試作は代表3ページだけに限定してください")
    for index, first in enumerate(INLINE_MATH_TRIALS):
        for second in INLINE_MATH_TRIALS[index + 1 :]:
            if first.source == second.source and (
                first.literal in second.literal or second.literal in first.literal
            ):
                raise BuildError(
                    "インラインMathML試作の完全一致文字列を包含させないでください: "
                    f"{first.trial_id}/{second.trial_id}"
                )
    for trial in INLINE_MATH_TRIALS:
        if (
            not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", trial.trial_id)
            or trial.source.is_absolute()
            or ".." in trial.source.parts
            or not trial.literal
            or trial.expected_occurrences < 1
            or not trial.aria_label
        ):
            raise BuildError(f"インラインMathML試作契約が不正です: {trial.trial_id}")
        try:
            presentation_root = ET.fromstring(
                "<math><semantics>" + trial.presentation + "</semantics></math>"
            )
        except ET.ParseError as exc:
            raise BuildError(
                f"インラインMathML試作をXMLとして解析できません: {trial.trial_id}"
            ) from exc
        allowed_tags = {"math", "semantics", "mrow", "mn", "mi", "mo", "mfrac"}
        for element in presentation_root.iter():
            if element.tag not in allowed_tags:
                raise BuildError(
                    f"インラインMathML試作に未許可要素があります: "
                    f"{trial.trial_id}: {element.tag}"
                )
            if element.attrib and not (
                element.tag == "mo"
                and element.attrib == {"class": "math-invisible-times"}
            ):
                raise BuildError(
                    f"インラインMathML試作に未許可属性があります: {trial.trial_id}"
                )
        path = source_root / trial.source
        if not path.is_file():
            raise BuildError(f"インラインMathML試作の正本がありません: {trial.source}")
        occurrences = path.read_text(encoding="utf-8").count(trial.literal)
        if occurrences != trial.expected_occurrences:
            raise BuildError(
                "インラインMathML試作の完全一致件数が変わりました: "
                f"{trial.source}: {trial.trial_id}: "
                f"{occurrences}/{trial.expected_occurrences}"
            )


def render_inline_math(trial: InlineMathTrial) -> str:
    """Render one path-and-literal allowlisted expression as native inline MathML."""
    return (
        '<span class="inline-math-shell">'
        '<span class="inline-math-scroll"'
        ' data-scroll-label="数式を横にスクロール">'
        '<math class="inline-math" display="inline"'
        f' data-math-id="{html.escape(trial.trial_id, quote=True)}"'
        f' aria-label="{html.escape(trial.aria_label, quote=True)}">'
        "<semantics>"
        + trial.presentation
        + '<annotation encoding="text/plain">'
        + html.escape(trial.literal)
        + "</annotation></semantics></math></span>"
        '<span class="inline-math-scroll-hint screen-only"'
        ' data-math-scroll-hint aria-hidden="true" hidden>'
        "↔ 数式は左右に動かせます"
        "</span></span>"
    )


@dataclass
class Doc:
    path: Path
    rel: Path
    output: Path
    kind: str
    title: str
    subject: str | None
    unit: str | None
    sha256: str
    frontmatter: bool
    tags: int
    answer_target: Path | None = None
    headings: list[tuple[int, str, str]] = field(default_factory=list)


@dataclass
class Unit:
    slug: str
    subject: str
    title: str
    docs: list[Doc]
    status: str = "候補ドラフト"
    estimated_time: str | None = None

    @property
    def lessons(self) -> list[Doc]:
        return sorted(
            (d for d in self.docs if d.kind == "lesson"),
            key=lambda d: natural_key(d.path.name),
        )

    @property
    def answers(self) -> list[Doc]:
        return sorted(
            (d for d in self.docs if d.kind == "answer"),
            key=lambda d: natural_key(d.path.name),
        )


@dataclass
class Stats:
    tagged_source: int = 0
    tagged_rendered: int = 0
    svg_references: int = 0
    svg_inlined: int = 0
    mathml_prototypes: int = 0
    inline_math_rendered: Counter[str] = field(default_factory=Counter)
    repaired_links: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class UpdateEntry:
    commit: str
    date: str
    subject: str
    title: str
    categories: tuple[str, ...]
    paths: tuple[str, ...]


@dataclass(frozen=True)
class CurriculumFamilySpec:
    slug: str
    school: str
    subject: str
    unit_id_prefix: str
    material_prefix: str

    @property
    def label(self) -> str:
        return f"{self.school} {self.subject}"


@dataclass(frozen=True)
class CurriculumItem:
    item_id: str
    title: str
    subject: str
    grade: str
    status: str
    lane: str | None
    kind: str


@dataclass
class CurriculumFamily:
    spec: CurriculumFamilySpec
    items: list[CurriculumItem]
    material_subjects: list[str]
    package_count: int
    lesson_page_count: int

    @property
    def availability(self) -> str:
        return "available" if self.package_count else "preparing"

    @property
    def status_counts(self) -> Counter[str]:
        return Counter(item.status for item in self.items)


def subject_unit_orders_from_source(source: Path) -> dict[str, list[str]]:
    """Read each public subject README instead of guessing an order from slugs."""
    result: dict[str, list[str]] = {}
    materials = source / "materials"
    for subject_dir in sorted(path for path in materials.iterdir() if path.is_dir()):
        readme = subject_dir / "README.md"
        if not readme.exists():
            continue
        raw = readme.read_text(encoding="utf-8")
        linked = re.findall(r"\]\(([^/()]+)/README\.md\)", raw)
        unique: list[str] = []
        for slug in linked:
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
                continue
            if not slug.startswith(subject_dir.name + "-"):
                continue
            if slug not in unique and (subject_dir / slug).is_dir():
                unique.append(slug)
        if not unique:
            continue
        if subject_dir.name == "jhs-math-3":
            learning = [
                slug
                for slug in unique
                if slug not in {"jhs-math-3-diagnostic", "jhs-math-3-appendix"}
            ]
            if not learning:
                raise BuildError(
                    "materials/jhs-math-3/README.md から学習順を取得できません"
                )
            unique = [
                slug
                for slug in (
                    "jhs-math-3-diagnostic",
                    *learning,
                    "jhs-math-3-appendix",
                )
                if (subject_dir / slug).is_dir()
            ]
        result[subject_dir.name] = unique
    return result


def unit_estimated_time(unit_dir: Path, slug: str) -> str | None:
    """Return only time estimates explicitly recorded in the source."""
    if slug.endswith("-diagnostic"):
        diagnostic = unit_dir / "diagnostic.md"
        if diagnostic.exists():
            diagnostic_raw = diagnostic.read_text(encoding="utf-8")
            _, _, metadata = strip_frontmatter(diagnostic_raw)
            value = metadata.get("所要時間目安")
            if value:
                return value
            # Japanese frontmatter keys are intentionally not part of the
            # general metadata parser.  This public display value is therefore
            # read explicitly from the source frontmatter.
            match = re.search(r"^所要時間目安\s*:\s*(.+?)\s*$", diagnostic_raw, re.MULTILINE)
            if match:
                return match.group(1).strip('"\'')
    lesson_map = unit_dir / "lesson_map.md"
    if not lesson_map.exists():
        return None
    raw = lesson_map.read_text(encoding="utf-8")
    match = re.search(r"全\s*([0-9]+(?:\.[0-9]+)?)\s*時間", raw[:4000])
    if match:
        return f"{match.group(1)}時間"
    match = re.search(r"合計\s*[:：]\s*\*\*?([0-9]+(?:\.[0-9]+)?)時間", raw)
    return f"{match.group(1)}時間" if match else None


def natural_key(value: str) -> tuple[object, ...]:
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", value)
    )


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Generated strings already use LF; omitting ``newline`` keeps compatibility
    # with the system Python 3.9 as well as current Python releases.
    path.write_text(value, encoding="utf-8")


def git(source: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(source), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def normalize_repository_url(value: str) -> str:
    return value.strip().rstrip("/").removesuffix(".git")


def validate_source_checkout(
    source: Path, expected_commit: str | None = None
) -> tuple[str, str, str, str]:
    """Require an untouched official checkout at one independently expected commit."""
    status = git(source, "status", "--porcelain", "--untracked-files=all")
    if status:
        raise BuildError("正本Git作業ツリーに未commit差分があります。正本は変更せずに再実行してください")
    origin = git(source, "config", "--get", "remote.origin.url")
    if normalize_repository_url(origin) != normalize_repository_url(REPO_URL):
        raise BuildError("正本originが公式ManabiGridリポジトリと一致しません")
    head = git(source, "rev-parse", "HEAD")
    if expected_commit is not None:
        if not re.fullmatch(r"[0-9a-f]{40}", expected_commit):
            raise BuildError("期待する正本SHAは小文字40桁で指定してください")
        verified_commit = expected_commit
        verification = "explicit_expected_sha"
    else:
        try:
            verified_commit = git(source, "rev-parse", "refs/remotes/origin/main")
        except subprocess.CalledProcessError as exc:
            raise BuildError(
                "正本のrefs/remotes/origin/mainを確認できません。fetch済みの公式cloneを使ってください"
            ) from exc
        verification = "fetched_origin_main"
    if head != verified_commit:
        raise BuildError(
            "正本HEADが検証対象の公式mainと一致しません: "
            f"head={head[:12]} expected={verified_commit[:12]}"
        )
    return status, origin, head, verification


UPDATE_FILE_SUFFIXES = {".gif", ".jpeg", ".jpg", ".md", ".png", ".svg", ".webp"}


def is_public_update_path(value: str) -> bool:
    """Limit the public timeline to source files that can change the exhibition."""
    if value in {"README.md", "NOTICE.md", "curriculum/PROGRESS_INDEX.md"}:
        return True
    if value.startswith("curriculum/registry/") and value.endswith(".md"):
        return True
    if value.startswith("docs/assets/"):
        return Path(value).suffix.lower() in UPDATE_FILE_SUFFIXES
    if value.startswith("materials/"):
        return Path(value).suffix.lower() in UPDATE_FILE_SUFFIXES
    return False


def update_categories(paths: Sequence[str]) -> tuple[str, ...]:
    labels: list[str] = []

    def add(label: str) -> None:
        if label not in labels:
            labels.append(label)

    for value in paths:
        suffix = Path(value).suffix.lower()
        if value == "NOTICE.md":
            add("権利・利用条件")
        elif value == "README.md":
            add("プロジェクト案内")
        elif value == "curriculum/PROGRESS_INDEX.md" or value.startswith("curriculum/registry/"):
            add("進捗・単元情報")
        elif suffix == ".md" and value.startswith("materials/"):
            add("教材")
        elif suffix in UPDATE_FILE_SUFFIXES - {".md"}:
            add("図版")
    return tuple(labels or ["サイト掲載内容"])


def update_title(subject: str, categories: Sequence[str]) -> str:
    """Make a public commit subject scannable without changing its meaning."""
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", subject).strip()
    value = re.sub(r"^[A-Za-z][A-Za-z0-9_-]*:\s*", "", value).strip()
    value = value.split("——", 1)[0].strip()
    value = re.sub(r"（[^）]{24,}）$", "", value).strip()
    if not value:
        value = "・".join(categories) + "を更新"
    if len(value) > 72:
        value = value[:71].rstrip() + "…"
    return value


def collect_update_history(source: Path, limit: int = 50) -> tuple[list[UpdateEntry], bool]:
    """Read a bounded, complete Git history without making runtime API calls."""
    if git(source, "rev-parse", "--is-shallow-repository").casefold() != "false":
        raise BuildError("更新履歴の生成には正本Git履歴の完全checkoutが必要です")
    entries: list[UpdateEntry] = []
    commit_rows = git(source, "rev-list", "--first-parent", "--parents", "HEAD").splitlines()
    for row in commit_rows:
        commit_and_parents = row.split()
        commit = commit_and_parents[0]
        if len(commit_and_parents) > 1:
            changed = git(
                source,
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                commit_and_parents[1],
                commit,
            ).split("\x00")
        else:
            changed = git(
                source,
                "diff-tree",
                "--root",
                "--no-renames",
                "-z",
                "--no-commit-id",
                "--name-only",
                "-r",
                commit,
            ).split("\x00")
        public_paths = tuple(sorted(value for value in changed if is_public_update_path(value)))
        if not public_paths:
            continue
        metadata = git(
            source,
            "show",
            "-s",
            "--format=%H%x00%cs%x00%s%x00",
            commit,
        ).split("\x00")
        if (
            len(metadata) != 4
            or metadata[3] != ""
            or not re.fullmatch(r"[0-9a-f]{40}", metadata[0])
        ):
            raise BuildError(f"正本Git履歴のメタデータを解析できません: {commit}")
        categories = update_categories(public_paths)
        entries.append(
            UpdateEntry(
                commit=metadata[0],
                date=metadata[1],
                subject=metadata[2],
                title=update_title(metadata[2], categories),
                categories=categories,
                paths=public_paths,
            )
        )
        if len(entries) > limit:
            return entries[:limit], True
    if not entries:
        raise BuildError("展示に関わる正本Git更新を1件も見つけられません")
    return entries, False


def strip_frontmatter(raw: str) -> tuple[str, bool, dict[str, str]]:
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return raw, False, {}
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            metadata: dict[str, str] = {}
            for line in lines[1:i]:
                match = re.match(r"^([A-Za-z_][\w-]*):\s*(.+?)\s*$", line)
                if match:
                    metadata[match.group(1)] = match.group(2).strip("\"'")
            return "\n".join(lines[i + 1 :]).lstrip("\n"), True, metadata
    raise BuildError("frontmatterの終端がありません")


def strip_generated_nav(text: str) -> str:
    text = re.sub(
        r"<!--\s*gen_nav:nav:start.*?<!--\s*gen_nav:nav:end\s*-->",
        "",
        text,
        flags=re.DOTALL,
    )
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)


def plain(value: str) -> str:
    value = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", value)
    value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
    value = re.sub(r"[`*_~]", "", value)
    value = re.sub(r"<[^>]+>", "", value)
    return html.unescape(value).strip()


def load_curriculum_contract() -> tuple[int, tuple[str, ...], list[CurriculumFamilySpec]]:
    """Load the small human-reviewed routing contract; never infer new families."""
    try:
        raw = json.loads(CURRICULUM_CONTRACT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BuildError(f"curriculum grid contractを読めません: {exc}") from exc
    version = raw.get("schema_version")
    source = raw.get("source")
    statuses = raw.get("status_values")
    rows = raw.get("families")
    if (
        version != 1
        or source != "curriculum/PROGRESS_INDEX.md"
        or not isinstance(statuses, list)
        or not statuses
        or len(statuses) != len(set(statuses))
        or not all(isinstance(value, str) and value for value in statuses)
        or not isinstance(rows, list)
        or not rows
    ):
        raise BuildError("curriculum grid contractのschemaが不正です")
    families: list[CurriculumFamilySpec] = []
    for row in rows:
        if not isinstance(row, dict):
            raise BuildError("curriculum grid contractのfamily行が不正です")
        fields = [
            row.get("slug"),
            row.get("school"),
            row.get("subject"),
            row.get("unit_id_prefix"),
            row.get("material_prefix"),
        ]
        if not all(isinstance(value, str) and value for value in fields):
            raise BuildError("curriculum grid contractのfamily項目が不足しています")
        families.append(CurriculumFamilySpec(*fields))
    actual_rows = tuple(
        (
            family.slug,
            family.school,
            family.subject,
            family.unit_id_prefix,
            family.material_prefix,
        )
        for family in families
    )
    if tuple(statuses) != EXPECTED_CURRICULUM_STATUSES:
        raise BuildError("curriculum grid contractの状態集合または順序が固定契約と一致しません")
    if actual_rows != EXPECTED_CURRICULUM_FAMILY_ROWS:
        raise BuildError("curriculum grid contractは中学・高校×5教科の固定10入口と一致しません")
    return version, tuple(statuses), families


def curriculum_table_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def curriculum_table_separator(cells: Sequence[str], width: int) -> bool:
    return len(cells) == width and all(
        re.fullmatch(r":?-{3,}:?", cell) for cell in cells
    )


def parse_curriculum_progress(
    source: Path, allowed_statuses: Sequence[str]
) -> tuple[list[CurriculumItem], list[CurriculumItem]]:
    """Parse only the two canonical flat tables in PROGRESS_INDEX.md."""
    progress = source / "curriculum/PROGRESS_INDEX.md"
    text = progress.read_text(encoding="utf-8")
    section = ""
    unit_header = False
    module_header = False
    unit_separator = False
    module_separator = False
    units: list[CurriculumItem] = []
    modules: list[CurriculumItem] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if line == "## 全単元一覧（unit_id 順）":
                section = "units"
            elif CURRICULUM_MODULE_HEADING.fullmatch(line):
                section = "modules"
            else:
                section = ""
            continue
        if section not in {"units", "modules"}:
            continue
        if not line:
            continue
        if not line.startswith("|"):
            raise BuildError(f"PROGRESS_INDEXの{section}表に表外または字下げされた行があります")
        cells = curriculum_table_cells(line)
        if section == "units" and cells == [
            "unit_id",
            "単元名",
            "科目",
            "学校段階・学年",
            "レーン",
            "状態",
        ]:
            if unit_header:
                raise BuildError("PROGRESS_INDEXの全単元一覧ヘッダが重複しています")
            unit_header = True
            continue
        if section == "modules" and cells == [
            "module_id",
            "名称",
            "科目",
            "学校段階・学年",
            "状態",
        ]:
            if module_header:
                raise BuildError("PROGRESS_INDEXの科目モジュール表ヘッダが重複しています")
            module_header = True
            continue
        if section == "units" and curriculum_table_separator(cells, 6):
            if not unit_header or unit_separator:
                raise BuildError("PROGRESS_INDEXの全単元一覧ヘッダが不正です")
            unit_separator = True
            continue
        if section == "modules" and curriculum_table_separator(cells, 5):
            if not module_header or module_separator:
                raise BuildError("PROGRESS_INDEXの科目モジュール表ヘッダが不正です")
            module_separator = True
            continue
        if section == "units":
            if not unit_header or not unit_separator:
                raise BuildError("PROGRESS_INDEXの全単元一覧ヘッダが不正です")
            if len(cells) != 6 or not re.fullmatch(r"`[^`]+`", cells[0]):
                raise BuildError("PROGRESS_INDEXの全単元一覧に不正な行があります")
            item_id, title, subject, grade, lane, status = cells
            units.append(
                CurriculumItem(
                    item_id.strip("`"),
                    plain(title),
                    plain(subject),
                    plain(grade),
                    plain(status),
                    plain(lane),
                    "unit",
                )
            )
        elif section == "modules":
            if not module_header or not module_separator:
                raise BuildError("PROGRESS_INDEXの科目モジュール表ヘッダが不正です")
            if len(cells) != 5 or not re.fullmatch(r"`[^`]+`", cells[0]):
                raise BuildError("PROGRESS_INDEXの科目モジュール表に不正な行があります")
            item_id, title, subject, grade, status = cells
            modules.append(
                CurriculumItem(
                    item_id.strip("`"),
                    plain(title),
                    plain(subject),
                    plain(grade),
                    plain(status),
                    None,
                    "module",
                )
            )
    if (
        not unit_header or not unit_separator or not units
        or not module_header or not module_separator or not modules
    ):
        raise BuildError("PROGRESS_INDEXの全単元一覧または科目モジュール表を取得できません")
    all_items = units + modules
    ids = [item.item_id for item in all_items]
    duplicate_ids = sorted(item_id for item_id, count in Counter(ids).items() if count > 1)
    if duplicate_ids:
        raise BuildError("PROGRESS_INDEXのIDが重複しています: " + ", ".join(duplicate_ids[:8]))
    allowed_subjects = {"数学", "英語", "国語", "理科", "社会"}
    allowed_status_set = set(allowed_statuses)
    for item in all_items:
        if not all((item.item_id, item.title, item.subject, item.grade, item.status)):
            raise BuildError(f"PROGRESS_INDEXに空欄があります: {item.item_id or '(IDなし)'}")
        if item.subject not in allowed_subjects:
            raise BuildError(f"PROGRESS_INDEXに未知の科目があります: {item.subject}")
        if item.status not in allowed_status_set:
            raise BuildError(f"PROGRESS_INDEXに未知の状態があります: {item.status}")
        if item.kind == "unit" and item.lane != "公開コア":
            raise BuildError(f"全単元一覧に未知のレーンがあります: {item.item_id}: {item.lane}")
    return units, modules


def collect_curriculum_families(
    source: Path,
    units: dict[str, Unit],
    specs: Sequence[CurriculumFamilySpec],
    curriculum_units: Sequence[CurriculumItem],
) -> list[CurriculumFamily]:
    """Join planned units and real material packages without conflating states."""
    by_spec: dict[str, list[CurriculumItem]] = {spec.slug: [] for spec in specs}
    for item in curriculum_units:
        matches = [spec for spec in specs if item.item_id.startswith(spec.unit_id_prefix)]
        if len(matches) != 1:
            raise BuildError(
                f"curriculum unitは入口にちょうど1回対応する必要があります: {item.item_id}"
            )
        spec = matches[0]
        if item.subject != spec.subject:
            raise BuildError(
                f"curriculum unitの科目と入口契約が一致しません: {item.item_id}"
            )
        by_spec[spec.slug].append(item)
    if any(not by_spec[spec.slug] for spec in specs):
        missing = [spec.slug for spec in specs if not by_spec[spec.slug]]
        raise BuildError("curriculum入口に単元がありません: " + ", ".join(missing))

    material_subjects = sorted({unit.subject for unit in units.values()})
    material_matches: dict[str, str] = {}
    for subject in material_subjects:
        matches = [
            spec
            for spec in specs
            if subject == spec.material_prefix
            or subject.startswith(spec.material_prefix + "-")
        ]
        if len(matches) != 1:
            raise BuildError(
                f"materials教科は入口にちょうど1回対応する必要があります: {subject}"
            )
        material_matches[subject] = matches[0].slug

    result: list[CurriculumFamily] = []
    for spec in specs:
        subjects = [
            subject for subject, family_slug in material_matches.items() if family_slug == spec.slug
        ]
        packages = [unit for unit in units.values() if unit.subject in subjects]
        result.append(
            CurriculumFamily(
                spec=spec,
                items=sorted(by_spec[spec.slug], key=lambda item: item.item_id),
                material_subjects=sorted(subjects, key=lambda subject: SUBJECTS[subject][1]),
                package_count=len(packages),
                lesson_page_count=sum(len(unit.lessons) for unit in packages),
            )
        )
    return result


def mathml_prototype(expression: str) -> str:
    """Render the one approved static MathML trial without a TeX runtime."""
    if expression != MATHML_PROTOTYPE_EXPRESSION:
        raise BuildError("MathML試作の対象外の式です")
    return (
        '<div class="math-block mathml-prototype"'
        ' data-scroll-label="数式を横にスクロール">'
        '<span class="formula-label">数式・MathML試作</span>'
        '<math display="block" aria-label="MNはBCに平行、MNはBCの2分の1">'
        '<semantics><mrow><mi>MN</mi><mo>∥</mo><mi>BC</mi><mo>,</mo>'
        '<mspace width="1em"></mspace><mi>MN</mi><mo>=</mo>'
        '<mfrac><mn>1</mn><mn>2</mn></mfrac><mi>BC</mi></mrow>'
        '<annotation encoding="application/x-tex">'
        + html.escape(expression)
        + '</annotation></semantics></math></div>'
    )


def title_of(raw: str, fallback: str) -> str:
    body, _, _ = strip_frontmatter(raw)
    match = re.search(r"^#\s+(.+?)\s*$", body, re.MULTILINE)
    return plain(match.group(1)) if match else fallback


def kind_of(path: Path) -> str:
    name = path.name
    if re.fullmatch(r"lesson_\d+\.md", name) or name in {
        "diagnostic.md",
        "student_textbook_print.md",
    }:
        return "lesson"
    if name.startswith("answer_key") or name == "diagnostic_answers.md":
        return "answer"
    if name.startswith("teacher_"):
        return "teacher"
    if name == "PROGRESS_INDEX.md":
        return "progress"
    if name in {"README.md", "lesson_map.md", "diagnostic_map.md", "appendix_map.md"}:
        return "overview"
    return "reference"


def output_for(rel: Path) -> Path:
    if rel == Path("curriculum/PROGRESS_INDEX.md"):
        return Path("progress/index.html")
    return Path("content") / rel.with_suffix(".html")


def collect_docs(source: Path) -> list[Doc]:
    materials = source / "materials"
    paths = sorted(materials.rglob("*.md"))
    paths.append(source / "curriculum/PROGRESS_INDEX.md")
    docs: list[Doc] = []
    for path in paths:
        raw = path.read_text(encoding="utf-8")
        body, fm, _ = strip_frontmatter(raw)
        rel = path.relative_to(source)
        try:
            material_rel = path.relative_to(materials)
        except ValueError:
            material_rel = None
        subject = (
            material_rel.parts[0]
            if material_rel and len(material_rel.parts) >= 2
            else None
        )
        unit = (
            material_rel.parts[1]
            if material_rel and len(material_rel.parts) >= 3
            else None
        )
        tag_count = sum(
            bool(re.fullmatch(r":::[a-z][a-z0-9_-]*\s*", line))
            for line in body.splitlines()
        )
        docs.append(
            Doc(
                path,
                rel,
                output_for(rel),
                kind_of(path),
                title_of(raw, path.stem),
                subject,
                unit,
                sha(path),
                fm,
                tag_count,
            )
        )
    return docs


def register_new_subjects(source: Path, docs: list[Doc]) -> None:
    """Add newly introduced subject folders while keeping known ordering."""
    discovered = sorted({doc.subject for doc in docs if doc.subject})
    for subject in discovered:
        if subject in SUBJECTS:
            continue
        readme = source / "materials" / subject / "README.md"
        label = (
            title_of(readme.read_text(encoding="utf-8"), subject)
            if readme.exists()
            else subject
        )
        SUBJECTS[subject] = (label, len(SUBJECTS))


def progress_statuses(source: Path) -> dict[str, str]:
    text = (source / "curriculum/PROGRESS_INDEX.md").read_text(encoding="utf-8")
    found: dict[str, str] = {}
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 4 and cells[2].startswith("`") and cells[2].endswith("`"):
            found[cells[2].strip("`")] = plain(cells[3])
    return found


def package_status(slug: str, statuses: dict[str, str]) -> str:
    """Use the exact registry state, or conservatively aggregate child units."""
    if slug in statuses:
        return statuses[slug]
    children = {
        status for unit_id, status in statuses.items() if unit_id.startswith(slug + "--")
    }
    if len(children) == 1:
        return children.pop()
    if children:
        order = {
            label: index
            for index, label in enumerate(
                (
                    "未着手",
                    "調査済",
                    "ドラフト",
                    "QA済",
                    "外部レビュー済",
                    "人間レビュー済",
                    "公開済",
                )
            )
        }
        return min(children, key=lambda label: order.get(label, -1))
    return "候補ドラフト"


def has_review_state_conflict(text: str, status: str) -> bool:
    """Flag stale in-document draft labels without changing canonical prose."""
    if status not in {"人間レビュー済", "公開済"}:
        return False
    return any(
        marker in text
        for marker in ("候補ドラフト", "人間レビュー前", "最終レビューはこれから")
    )


def collect_units(source: Path, docs: list[Doc]) -> dict[str, Unit]:
    grouped: dict[str, list[Doc]] = defaultdict(list)
    for doc in docs:
        if doc.unit:
            grouped[doc.unit].append(doc)
    statuses = progress_statuses(source)
    result: dict[str, Unit] = {}
    for slug, items in grouped.items():
        subject = items[0].subject
        assert subject
        readme = source / "materials" / subject / slug / "README.md"
        unit_title = title_of(readme.read_text(encoding="utf-8"), slug)
        unit_title = re.sub(r"\s+[—–-]\s+単元の目次$", "", unit_title)
        result[slug] = Unit(
            slug,
            subject,
            unit_title,
            items,
            package_status(slug, statuses),
            unit_estimated_time(readme.parent, slug),
        )
    return result


def quote_path(value: str) -> str:
    if "#" in value:
        path, fragment = value.split("#", 1)
        return urllib.parse.quote(path, safe="/:.") + "#" + urllib.parse.quote(
            fragment, safe="-._~"
        )
    return urllib.parse.quote(value, safe="/:.")


def rel_href(current: Path, target: Path, fragment: str = "") -> str:
    value = posixpath.relpath(target.as_posix(), current.parent.as_posix() or ".")
    if fragment:
        value += "#" + fragment
    return quote_path(value)


class Resolver:
    def __init__(
        self,
        source: Path,
        docs: list[Doc],
        media: dict[Path, Path],
        units: dict[str, Unit],
        stats: Stats,
    ) -> None:
        self.source = source
        self.docs = {d.path.resolve(): d for d in docs}
        self.media = {p.resolve(): out for p, out in media.items()}
        self.units = units
        self.stats = stats

    @staticmethod
    def split_target(raw: str) -> tuple[str, str]:
        raw = raw.strip()
        if raw.startswith("<") and ">" in raw:
            raw = raw[1 : raw.index(">")]
        raw = re.split(r"\s+[\"']", raw, maxsplit=1)[0]
        parts = raw.split("#", 1)
        return urllib.parse.unquote(parts[0]), urllib.parse.unquote(parts[1]) if len(parts) == 2 else ""

    def resolve(self, doc: Doc, raw: str) -> tuple[str, Path | None]:
        target, fragment = self.split_target(raw)
        if target.startswith(("https://", "http://")):
            return target + (("#" + fragment) if fragment else ""), None
        if target == "" and fragment:
            return "#" + quote_path(fragment), doc.path
        if "issues" in target and target.startswith("../"):
            return ISSUE_URL, None
        candidate = (doc.path.parent / target).resolve()
        if candidate in self.docs:
            target_doc = self.docs[candidate]
            return rel_href(doc.output, target_doc.output, fragment), candidate
        if candidate.suffix.lower() == ".svg":
            if candidate in self.media:
                return rel_href(doc.output, self.media[candidate], fragment), candidate
        if candidate.suffix.lower() == ".html":
            md = candidate.with_suffix(".md").resolve()
            if md in self.docs:
                return rel_href(doc.output, self.docs[md].output, fragment), md
            if doc.unit:
                return rel_href(doc.output, Path("units") / doc.unit / "index.html", fragment), None
        if candidate.is_dir():
            try:
                parts = candidate.relative_to(self.source / "materials").parts
            except ValueError:
                parts = ()
            if len(parts) == 1 and parts[0] in SUBJECTS:
                return rel_href(doc.output, Path("subjects") / parts[0] / "index.html", fragment), None
            if len(parts) >= 2 and parts[1] in self.units:
                return rel_href(doc.output, Path("units") / parts[1] / "index.html", fragment), None
        if candidate.exists():
            relative = candidate.relative_to(self.source)
            route = "tree" if candidate.is_dir() else "blob"
            value = (
                f"{REPO_URL}/{route}/{BUILD_CONTEXT['commit']}/"
                f"{urllib.parse.quote(relative.as_posix())}"
            )
            return value + (("#" + urllib.parse.quote(fragment)) if fragment else ""), None
        self.stats.repaired_links.append(
            {"source": doc.rel.as_posix(), "original": raw, "resolved": REPO_URL}
        )
        return REPO_URL, None


class Anchors:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()

    def make(self, value: str) -> str:
        # Keep literal underscores in identifiers such as ``unit_id`` and
        # ``public_core``; the general display-text helper treats underscores
        # as Markdown emphasis markers.
        value = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", value)
        value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
        value = re.sub(r"[`*~]", "", value)
        value = re.sub(r"<[^>]+>", "", value)
        value = unicodedata.normalize("NFKC", html.unescape(value).strip()).casefold()
        # Match GitHub's heading anchors closely: Unicode letters and
        # underscores survive, punctuation is removed, and each space becomes
        # a hyphen (so "A × B" intentionally produces "a--b").
        value = re.sub(r"[^\w\s\-]", "", value)
        value = re.sub(r"\s", "-", value).strip("-") or "section"
        count = self.counts[value]
        self.counts[value] += 1
        return value if count == 0 else f"{value}-{count}"


class Markdown:
    IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
    LINK = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)]+)\)")
    CODE = re.compile(r"`([^`\n]+)`")

    def __init__(self, doc: Doc, resolver: Resolver, stats: Stats, progress: bool = False) -> None:
        self.doc = doc
        self.resolver = resolver
        self.stats = stats
        self.progress = progress
        self.anchors = Anchors()
        self.headings: list[tuple[int, str, str]] = []
        self.first_h1 = True
        self.svg_serial = 0
        self.table_serial = 0
        self.current_section = ""
        self.inline_math_counts: Counter[str] = Counter()

    def inline(self, value: str) -> str:
        tokens: list[str] = []

        def hold(rendered: str) -> str:
            key = f"@@MGTOKEN{len(tokens)}@@"
            tokens.append(rendered)
            return key

        value = self.CODE.sub(lambda m: hold(f"<code>{html.escape(m.group(1))}</code>"), value)

        def image_repl(match: re.Match[str]) -> str:
            alt = plain(match.group(1))
            href, path = self.resolver.resolve(self.doc, match.group(2))
            if not path or path.suffix.lower() != ".svg" or not path.exists():
                return hold(f'<a href="{html.escape(href, quote=True)}">{html.escape(alt or "図版")}</a>')
            svg = path.read_text(encoding="utf-8")
            validate_svg_source(svg, path)
            svg = re.sub(r"^\s*<\?xml[^>]*>\s*", "", svg)
            svg = re.sub(r"^\s*<!DOCTYPE[^>]*>\s*", "", svg)

            # SVG fragment ids share the surrounding HTML document's global id
            # namespace.  Prefix each inlined figure so repeated pattern ids
            # such as h45 cannot collide with another figure or heading.
            self.svg_serial += 1
            try:
                asset_rel = path.resolve().relative_to(self.resolver.source.resolve())
            except ValueError as exc:
                raise BuildError(f"{path}: 正本root外のSVGは埋め込めません") from exc
            prefix = svg_id_prefix(self.doc.rel, asset_rel, self.svg_serial)
            id_pattern = re.compile(r"\bid=([\"'])([^\"']+)\1")
            id_map = {old: prefix + old for _, old in id_pattern.findall(svg)}
            svg = id_pattern.sub(
                lambda m: f'id={m.group(1)}{id_map[m.group(2)]}{m.group(1)}', svg
            )
            # The guard accepts normalized local clip references. Canonicalize
            # their spelling before prefixing ids, including CSS/XML escapes.
            svg = re.sub(
                r"\bclip-path\s*=\s*([\"'])([^\"'<>]*)\1",
                lambda m: "clip-path=" + m.group(1)
                + html.escape(normalized_css_value(html.unescape(m.group(2))).strip(), quote=True)
                + m.group(1),
                svg,
            )
            svg = re.sub(
                r"url\(\s*#([^\s()'\"]+)\s*\)",
                lambda m: f"url(#{id_map.get(m.group(1), m.group(1))})",
                svg,
            )
            svg = re.sub(
                r"\b((?:xlink:)?href)=([\"'])#([^\"']+)\2",
                lambda m: (
                    f'{m.group(1)}={m.group(2)}#{id_map.get(m.group(3), m.group(3))}{m.group(2)}'
                ),
                svg,
            )
            svg = re.sub(
                r"\b(aria-(?:labelledby|describedby))=([\"'])([^\"']+)\2",
                lambda m: (
                    f'{m.group(1)}={m.group(2)}'
                    + " ".join(id_map.get(token, token) for token in m.group(3).split())
                    + m.group(2)
                ),
                svg,
            )

            def ensure_svg_text_id(
                svg_value: str,
                tag: str,
                fallback_id: str,
                fallback_text: str,
            ) -> tuple[str, str]:
                match = re.search(
                    rf"<{tag}\b([^>]*)>(.*?)</{tag}>",
                    svg_value,
                    flags=re.IGNORECASE | re.DOTALL,
                )
                if match:
                    id_match = re.search(r"\bid=[\"']([^\"']+)[\"']", match.group(1))
                    if id_match:
                        return svg_value, id_match.group(1)
                    opening = re.match(rf"<{tag}\b[^>]*>", match.group(0), re.IGNORECASE)
                    assert opening
                    decorated = opening.group(0)[:-1] + f' id="{fallback_id}">'
                    return (
                        svg_value[: match.start()]
                        + decorated
                        + match.group(0)[opening.end() :]
                        + svg_value[match.end() :],
                        fallback_id,
                    )
                opening = re.search(r"<svg\b[^>]*>", svg_value, re.IGNORECASE)
                if not opening:
                    raise BuildError(f"{self.doc.rel}: SVGの開始タグがありません")
                inserted = (
                    f'<{tag} id="{fallback_id}">{html.escape(fallback_text)}</{tag}>'
                )
                return (
                    svg_value[: opening.end()] + inserted + svg_value[opening.end() :],
                    fallback_id,
                )

            fallback_text = alt or "教材の図"
            svg, title_id = ensure_svg_text_id(
                svg, "title", prefix + "title", fallback_text
            )
            svg, desc_id = ensure_svg_text_id(
                svg, "desc", prefix + "desc", fallback_text
            )
            svg = re.sub(
                rf"(<desc\b[^>]*\bid=[\"']{re.escape(desc_id)}[\"'][^>]*>).*?(</desc>)",
                lambda m: m.group(1) + html.escape(fallback_text) + m.group(2),
                svg,
                count=1,
                flags=re.IGNORECASE | re.DOTALL,
            )

            view_box = re.search(r"\bviewBox=[\"']([^\"']+)[\"']", svg, re.IGNORECASE)
            wide = False
            compact_panoramic = False
            if view_box:
                wide, compact_panoramic = svg_viewbox_layout(view_box.group(1))
            figure_classes = ["lesson-figure"]
            if wide:
                figure_classes.append("figure-wide")
            if compact_panoramic:
                figure_classes.append("figure-panoramic")
            figure_class = " ".join(figure_classes)
            attrs = (
                f' class="{figure_class}" role="img" focusable="false"'
                f' aria-labelledby="{title_id}" aria-describedby="{desc_id}"'
            )

            def decorate_svg(match: re.Match[str]) -> str:
                opening = re.sub(
                    r"\s+(?:class|role|focusable|aria-label|aria-labelledby|aria-describedby)=([\"']).*?\1",
                    "",
                    match.group(0),
                    flags=re.IGNORECASE,
                )
                return opening[:-1] + attrs + ">"

            svg = re.sub(r"<svg\b[^>]*>", decorate_svg, svg, count=1, flags=re.IGNORECASE)
            self.stats.svg_references += 1
            self.stats.svg_inlined += 1
            caption = f"<figcaption>{html.escape(alt)}</figcaption>" if alt else ""
            figure_shell_classes = ["svg-figure"]
            if wide:
                figure_shell_classes.append("is-wide")
            if compact_panoramic:
                figure_shell_classes.append("is-panoramic")
            figure_shell_class = " ".join(figure_shell_classes)
            scroll_attrs = (
                ' data-scroll-label="図を横にスクロール"'
                if wide
                else ""
            )
            hint = (
                '<p class="figure-scroll-hint screen-only" data-scroll-hint hidden>'
                "→ よこにスクロール</p>"
                if wide
                else ""
            )
            return hold(
                f'<figure class="{figure_shell_class}"><div class="figure-scroll"{scroll_attrs}>{svg}</div>'
                f"{hint}{caption}"
                f'<a class="figure-source screen-only" href="{href}" target="_blank"'
                f' rel="noopener" data-figure-open'
                f' data-figure-title="{html.escape(fallback_text, quote=True)}">'
                "図を大きく見る</a></figure>"
            )

        value = self.IMAGE.sub(image_repl, value)

        def link_repl(match: re.Match[str]) -> str:
            label = plain(match.group(1))
            href, _ = self.resolver.resolve(self.doc, match.group(2))
            external = href.startswith(("https://", "http://"))
            attrs = (
                ' class="external-link" target="_blank"'
                ' rel="noopener noreferrer external" referrerpolicy="no-referrer"'
                if external
                else ""
            )
            rendered_label = annotate_english_passages(html.escape(label))
            return hold(
                f'<a href="{html.escape(href, quote=True)}"{attrs}>{rendered_label}</a>'
            )

        value = self.LINK.sub(link_repl, value)

        # Inline mathematics is intentionally not inferred from punctuation.
        # Only a reviewed source path + exact literal pair can reach MathML.
        for trial in inline_math_trials_for(self.doc.rel):
            occurrences = value.count(trial.literal)
            if not occurrences:
                continue
            value = value.replace(trial.literal, hold(render_inline_math(trial)))
            self.inline_math_counts[trial.trial_id] += occurrences
            self.stats.inline_math_rendered[trial.trial_id] += occurrences

        value = value.replace("<u>", hold("<u>")).replace("</u>", hold("</u>"))
        rendered = html.escape(value, quote=False)
        rendered = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", rendered)
        rendered = re.sub(r"~~(.+?)~~", r"<del>\1</del>", rendered)
        rendered = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", rendered)
        rendered = re.sub(r" {2,}\n", "<br>\n", rendered).replace("\n", " ")
        rendered = annotate_english_passages(rendered)
        for index, token in enumerate(tokens):
            rendered = rendered.replace(f"@@MGTOKEN{index}@@", token)
        return rendered

    def paragraph(self, value: str) -> str:
        """Render paragraph text, lifting real Markdown images into blocks.

        Twenty-three source figures share a line with an exercise number or
        explanatory text.  A semantic ``figure`` cannot live inside ``p``, so
        keep the surrounding text as paragraphs and place the figure between
        them.  Image-looking examples inside inline code remain ordinary code.
        """
        code_ranges = [(m.start(), m.end()) for m in self.CODE.finditer(value)]
        images = [
            match
            for match in self.IMAGE.finditer(value)
            if not any(start <= match.start() < end for start, end in code_ranges)
        ]
        if not images:
            return f"<p>{self.inline(value)}</p>"
        parts: list[str] = []
        cursor = 0
        for match in images:
            before = value[cursor : match.start()].strip()
            if before:
                parts.append(f"<p>{self.inline(before)}</p>")
            parts.append(self.inline(match.group(0)))
            cursor = match.end()
        after = value[cursor:].strip()
        if after:
            parts.append(f"<p>{self.inline(after)}</p>")
        return "".join(parts)

    @staticmethod
    def list_match(line: str) -> re.Match[str] | None:
        return re.match(r"^\s*([-+*]|\d+[.)])\s+(.+)$", line)

    @staticmethod
    def indent_width(line: str) -> int:
        return len(line) - len(line.lstrip(" \t"))

    def list_block(self, lines: list[str], index: int) -> tuple[str, int]:
        """Render one Markdown list while preserving source item numbers.

        Educational exercises frequently continue an item on an indented next
        line and some answer keys start a list at a number other than 1.  Both
        carry meaning, so they must not be flattened or renumbered.
        """
        first = self.list_match(lines[index])
        if not first:
            raise BuildError(f"{self.doc.rel}: list parser called on non-list line")
        base_indent = self.indent_width(lines[index])
        ordered = first.group(1)[0].isdigit()
        tag = "ol" if ordered else "ul"
        items: list[str] = []
        first_number: int | None = None
        next_display_number: int | None = None

        while index < len(lines):
            match = self.list_match(lines[index])
            if not match or self.indent_width(lines[index]) != base_indent:
                break
            marker = match.group(1)
            if marker[0].isdigit() != ordered:
                break

            number = int(re.match(r"\d+", marker).group()) if ordered else None
            if first_number is None and number is not None:
                first_number = number
                next_display_number = number + 1
                value_attr = ""
            elif number is not None:
                expected = next_display_number if next_display_number is not None else number
                # Markdown authors commonly write every source marker as
                # ``1.`` to request automatic numbering.  Preserve that
                # convention; only force a value for an intentional jump.
                if number in {1, expected}:
                    displayed = expected
                    value_attr = ""
                else:
                    displayed = number
                    value_attr = f' value="{number}"'
                next_display_number = displayed + 1
            else:
                value_attr = ""
            item_lines = [match.group(2)]
            index += 1

            while index < len(lines):
                current = lines[index]
                current_match = self.list_match(current)
                current_indent = self.indent_width(current)
                if current_match and current_indent == base_indent:
                    break
                if not current.strip():
                    lookahead = index + 1
                    while lookahead < len(lines) and not lines[lookahead].strip():
                        lookahead += 1
                    if lookahead >= len(lines):
                        index = lookahead
                        break
                    next_match = self.list_match(lines[lookahead])
                    next_indent = self.indent_width(lines[lookahead])
                    if next_match and next_indent == base_indent:
                        index = lookahead
                        break
                    if next_indent <= base_indent:
                        break
                    item_lines.append("")
                    index += 1
                    continue
                if current_indent <= base_indent:
                    break
                # Remove the parent list's continuation indent while retaining
                # enough indentation for a nested list to be recognized.
                cut = min(current_indent, base_indent + 2)
                item_lines.append(current[cut:])
                index += 1

            items.append(f"<li{value_attr}>{self.blocks(item_lines)}</li>")

        start = f' start="{first_number}"' if first_number is not None else ""
        return f"<{tag}{start}>{''.join(items)}</{tag}>", index

    @staticmethod
    def table_separator(line: str) -> bool:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c) for c in cells)

    @staticmethod
    def split_table(line: str) -> list[str]:
        # 正本に5行ある未エスケープの絶対値記号 |a| 等を先に保護する。
        protected: list[str] = []

        def protect(match: re.Match[str]) -> str:
            before = match.string[:match.start()]
            backslashes = len(before) - len(before.rstrip("\\"))
            if backslashes % 2:
                return match.group(0)
            protected.append(match.group(0))
            return f"@@ABS{len(protected) - 1}@@"

        value = line.strip()
        if value.startswith("|"):
            value = value[1:]
        trailing_backslashes = len(value[:-1]) - len(value[:-1].rstrip("\\"))
        if value.endswith("|") and trailing_backslashes % 2 == 0:
            value = value[:-1]
        value = re.sub(r"\|[A-Za-z][A-Za-z0-9′']*\|", protect, value)
        cells: list[str] = []
        buffer: list[str] = []
        escaped = False
        in_code = False
        for char in value:
            if escaped:
                if char == "|":
                    # GFM: an escaped pipe is literal cell text, not a separator.
                    buffer[-1] = "|"
                else:
                    buffer.append(char)
                escaped = False
            elif char == "\\":
                buffer.append(char)
                escaped = True
            elif char == "`":
                buffer.append(char)
                in_code = not in_code
            elif char == "|" and not in_code:
                cells.append("".join(buffer).strip())
                buffer = []
            else:
                buffer.append(char)
        cells.append("".join(buffer).strip())
        for i, cell in enumerate(cells):
            for number, original in enumerate(protected):
                cell = cell.replace(f"@@ABS{number}@@", original)
            cells[i] = cell
        return cells

    def table(self, lines: list[str], index: int) -> tuple[str, int]:
        headers = self.split_table(lines[index])
        plain_headers = [plain(header) for header in headers]
        status_index = plain_headers.index("状態") if "状態" in plain_headers else None
        canonical_progress_table = bool(
            self.progress
            and plain_headers
            and plain_headers[0] == "unitid"
            and status_index is not None
        )
        row_header_index = 0 if plain_headers and plain_headers[0] == "" else None
        display_indexes = list(range(len(headers)))
        if canonical_progress_table:
            # The source remains sorted by unit_id, but the exhibition leads
            # with information a reader can recognise on a narrow screen.
            preferred = ["単元名", "状態", "科目", "学校段階・学年", "レーン", "unitid"]
            display_indexes = [
                plain_headers.index(label)
                for label in preferred
                if label in plain_headers
            ]
            display_indexes.extend(
                index for index in range(len(headers)) if index not in display_indexes
            )
        self.table_serial += 1
        index += 2
        rows: list[list[str]] = []
        while index < len(lines) and "|" in lines[index] and lines[index].strip():
            rows.append(self.split_table(lines[index]))
            index += 1
        header_html = "".join(
            '<th scope="col">'
            + (
                '<span class="sr-only">行</span>'
                if index == row_header_index
                else self.inline(headers[index])
            )
            + '</th>'
            for index in display_indexes
        )
        body: list[str] = []
        for row in rows:
            row += [""] * max(0, len(headers) - len(row))
            attrs = ""
            if self.progress:
                attrs = (
                    ' data-search-item data-search="'
                    + html.escape(plain(" ".join(row)).casefold(), quote=True)
                    + '"'
                )
                if status_index is not None and status_index < len(row):
                    attrs += (
                        ' data-status="'
                        + html.escape(plain(row[status_index]), quote=True)
                        + '"'
                    )
                if canonical_progress_table:
                    attrs += " data-progress-canonical-row"
            cells = "".join(
                (
                    f'<th scope="row">{self.inline(row[index])}</th>'
                    if index == row_header_index
                    else f"<td>{self.inline(row[index])}</td>"
                )
                for index in display_indexes
            )
            body.append(f"<tr{attrs}>{cells}</tr>")
        table_name = plain("・".join(headers[index] for index in display_indexes[:3])) or "データ"
        table_label = f"{table_name}の表（{self.table_serial}）"
        table_html = (
            '<div class="table-wrap" data-scroll-label="'
            + html.escape(table_label, quote=True)
            + '">'
            f"<table><thead><tr>{header_html}</tr></thead>"
            f"<tbody>{''.join(body)}</tbody></table></div>"
        )
        if self.progress and len(rows) > 12:
            disclosure_label = self.current_section or table_name
            table_html = (
                '<details class="progress-table-disclosure" data-progress-disclosure'
                + (" data-progress-canonical" if canonical_progress_table else "")
                + ">"
                f'<summary><span>{html.escape(disclosure_label)}</span>'
                f'<span class="disclosure-count">{len(rows)}行</span></summary>'
                '<p class="table-scroll-hint screen-only" aria-hidden="true">→ 表は横にスクロールできます</p>'
                f"{table_html}</details>"
            )
        return table_html, index

    def container(self, lines: list[str], index: int, tag: str) -> tuple[str, int]:
        inner: list[str] = []
        depth = 1
        index += 1
        while index < len(lines):
            opener = re.fullmatch(r":::([a-z][a-z0-9_-]*)\s*", lines[index])
            if opener:
                depth += 1
            elif re.fullmatch(r":::\s*", lines[index]):
                depth -= 1
                if depth == 0:
                    break
            inner.append(lines[index])
            index += 1
        if depth:
            raise BuildError(f"{self.doc.rel}: ::: {tag} が閉じていません")
        self.stats.tagged_rendered += 1
        if tag == "internal":
            return "<!-- internal block omitted from public display -->", index + 1
        return (
            f'<div class="callout callout-{tag}" role="note" aria-label="{html.escape(TAG_LABEL[tag], quote=True)}">'
            f'<div class="callout-label">{TAG_LABEL[tag]}</div>'
            f"{self.blocks(inner)}</div>",
            index + 1,
        )

    def blocks(self, lines: list[str]) -> str:
        out: list[str] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            if not line.strip():
                i += 1
                continue
            opener = re.fullmatch(r":::([a-z][a-z0-9_-]*)\s*", line)
            if opener:
                tag = opener.group(1)
                if tag not in TAGS:
                    raise BuildError(f"{self.doc.rel}: 未対応タグ {tag}")
                rendered, i = self.container(lines, i, tag)
                out.append(rendered)
                continue
            if re.fullmatch(r":::\s*", line):
                raise BuildError(f"{self.doc.rel}: 対応しない :::")
            fence = re.match(r"^```\s*([^`\s]*)", line)
            if fence:
                language = fence.group(1) or "text"
                code: list[str] = []
                i += 1
                while i < len(lines) and not re.match(r"^```\s*$", lines[i]):
                    code.append(lines[i])
                    i += 1
                if i == len(lines):
                    raise BuildError(f"{self.doc.rel}: code fence が閉じていません")
                out.append(
                    f'<pre><code class="language-{html.escape(language)}">'
                    f"{html.escape(chr(10).join(code))}</code></pre>"
                )
                i += 1
                continue
            if line.strip().startswith("$$"):
                math_lines = [line]
                if line.strip() == "$$":
                    i += 1
                    while i < len(lines):
                        math_lines.append(lines[i])
                        if lines[i].strip() == "$$":
                            break
                        i += 1
                math_text = "\n".join(math_lines).strip()
                if math_text.startswith("$$") and math_text.endswith("$$"):
                    math_text = math_text[2:-2].strip()
                if (
                    self.doc.rel == MATHML_PROTOTYPE_SOURCE
                    and math_text == MATHML_PROTOTYPE_EXPRESSION
                ):
                    out.append(mathml_prototype(math_text))
                    self.stats.mathml_prototypes += 1
                    i += 1
                    continue
                # The source uses only these two TeX commands.  Render their
                # plain, equivalent Unicode forms so no external math runtime
                # or raw command text is needed.
                math_text = math_text.replace(r"\quad", "\u2003").replace(
                    r"\frac{1}{2}", "½"
                )
                unsupported = re.findall(r"\\[A-Za-z]+", math_text)
                if unsupported:
                    raise BuildError(
                        f"{self.doc.rel}: 未対応の数式コマンド {', '.join(sorted(set(unsupported)))}"
                    )
                out.append(
                    '<div class="math-block" aria-label="数式">'
                    '<span class="formula-label">数式</span><code>'
                    + html.escape(math_text)
                    + "</code></div>"
                )
                i += 1
                continue
            heading = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
            if heading:
                level = len(heading.group(1))
                heading_text = heading.group(2)
                anchor = self.anchors.make(heading_text)
                self.headings.append((level, plain(heading_text), anchor))
                self.current_section = plain(heading_text)
                if level == 1 and self.first_h1:
                    self.first_h1 = False
                    i += 1
                    continue
                level = max(2, level)
                out.append(
                    f'<h{level} id="{html.escape(anchor)}">'
                    f"{self.inline(heading_text)}</h{level}>"
                )
                i += 1
                continue
            if i + 1 < len(lines) and "|" in line and self.table_separator(lines[i + 1]):
                rendered, i = self.table(lines, i)
                out.append(rendered)
                continue
            list_item = self.list_match(line)
            if list_item:
                rendered, i = self.list_block(lines, i)
                out.append(rendered)
                continue
            if line.lstrip().startswith(">"):
                quoted: list[str] = []
                while i < len(lines) and lines[i].lstrip().startswith(">"):
                    quoted.append(re.sub(r"^\s*>\s?", "", lines[i]))
                    i += 1
                quoted_source = "\n".join(quoted)
                quoted_plain = plain(quoted_source)
                # Only classify an explicitly bold opening label/statement.
                # Words such as "公式" or "定理" later in an example, quote,
                # or production note must not promote the whole block.
                opening = re.match(r"^\s*\*\*(.+?)\*\*(?:\s|$)", quoted[0])
                opening_plain = plain(opening.group(1)) if opening else ""
                key_term = opening_plain.startswith("【ことば】")
                explicit_formula = bool(opening and "公式" in opening_plain)
                theorem = bool(opening and "定理" in opening_plain)
                definition = bool(
                    opening
                    and (
                        key_term
                        or "定義" in opening_plain
                        or re.search(r"という[。．]?$", opening_plain)
                    )
                )
                equation = bool(
                    opening
                    and len(opening_plain) <= 220
                    and re.search(r"(?:＝|(?<![<>])=|≒|∝)", opening_plain)
                )
                block_class = (
                    ' class="formula-block"'
                    if equation or definition or explicit_formula or theorem or key_term
                    else ""
                )
                block_label = (
                    '<span class="formula-label">公式</span>'
                    if explicit_formula
                    else '<span class="formula-label">定理</span>'
                    if theorem
                    else '<span class="formula-label">定義</span>'
                    if definition or key_term
                    else '<span class="formula-label">式</span>' if equation else ""
                )
                out.append(
                    f"<blockquote{block_class}>{block_label}{self.blocks(quoted)}</blockquote>"
                )
                continue
            if re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", line):
                out.append("<hr>")
                i += 1
                continue
            # A figure is a block element.  Emitting it directly avoids the
            # invalid ``<p><figure>`` nesting browsers would otherwise repair
            # differently.
            if self.IMAGE.fullmatch(line.strip()):
                out.append(self.inline(line.strip()))
                i += 1
                continue
            paragraph = [line]
            i += 1
            while i < len(lines) and lines[i].strip():
                next_line = lines[i]
                if (
                    next_line.startswith(":::")
                    or re.match(r"^(#{1,6})\s+", next_line)
                    or re.match(r"^```", next_line)
                    or next_line.strip().startswith("$$")
                    or self.IMAGE.fullmatch(next_line.strip())
                    or self.list_match(next_line)
                    or next_line.lstrip().startswith(">")
                    or (
                        i + 1 < len(lines)
                        and "|" in next_line
                        and self.table_separator(lines[i + 1])
                    )
                ):
                    break
                paragraph.append(next_line)
                i += 1
            out.append(self.paragraph(chr(10).join(paragraph)))
        return "\n".join(out)

    def render(self, raw: str) -> str:
        body, frontmatter, _ = strip_frontmatter(raw)
        if frontmatter != self.doc.frontmatter:
            raise BuildError(f"{self.doc.rel}: frontmatter検出が不安定です")
        rendered = self.blocks(strip_generated_nav(body).splitlines())
        expected_inline_math = Counter(
            {
                trial.trial_id: trial.expected_occurrences
                for trial in inline_math_trials_for(self.doc.rel)
            }
        )
        if self.inline_math_counts != expected_inline_math:
            raise BuildError(
                f"{self.doc.rel}: インラインMathML描画件数が契約と不一致です: "
                f"{dict(self.inline_math_counts)}/{dict(expected_inline_math)}"
            )
        self.doc.headings = self.headings
        return rendered


def external(url: str, label: str) -> str:
    return (
        f'<a class="external-link" href="{html.escape(url, quote=True)}"'
        ' target="_blank" rel="noopener noreferrer external"'
        ' referrerpolicy="no-referrer">'
        f"{html.escape(label)}<span class=\"sr-only\">"
        "（外部サイト・新しいタブで開きます）</span></a>"
    )


def footer() -> str:
    commit = BUILD_CONTEXT["commit"]
    commit_short = commit[:8] if commit != "unknown" else "不明"
    commit_url = f"{REPO_URL}/tree/{commit}" if commit != "unknown" else REPO_URL
    notice_url = f"{REPO_URL}/blob/{commit}/NOTICE.md" if commit != "unknown" else f"{REPO_URL}/blob/main/NOTICE.md"
    return f"""
<footer class="site-footer">
  <div class="container footer-grid">
    <section>
      <h2>出典と利用条件</h2>
      <p>出典: {external(REPO_URL, "ManabiGrid（まなびグリッド） " + REPO_URL)} ／ 教材ライセンス: {external(CC_URL, "CC BY 4.0")}</p>
      <p>{external(notice_url, "引用・第三者資料・名称など、ライセンスの権利除外を見る")}</p>
      <p>表示形式のみ変更（Markdown→HTML）。教材本文の意味・数値は変更していません。</p>
      <p class="snapshot-note">この展示は正本コミット {external(commit_url, commit_short)}（{html.escape(BUILD_CONTEXT['generated_date'])}生成）のスナップショットです。展示版の正本はGitHubにあります。</p>
      <p>ManabiGridの展示版です。学校・公的機関の公式教材や公認サイトではありません。</p>
    </section>
    <section>
      <h2>誤りを見つけたら教えてください</h2>
      <p>{external(ISSUE_URL, "GitHubで誤りを報告")} ／ {external(FORM_URL, "おたよりフォーム")}</p>
      <p class="safety-note"><strong>大切:</strong> GitHubに書いた内容はインターネット全体に公開されます。名前・学校名・住所・連絡先・顔写真などを書かないでください。フォームはManabiGrid運営へ名前やメールアドレスを渡さず送れます。Google Forms側のデータ取扱いにはGoogleの規約が適用されます。</p>
    </section>
  </div>
</footer>"""


def page_end_nav(current: Path, local_href) -> str:
    if current == Path("index.html"):
        destination = Path("browse/index.html")
        destination_label = "教材をさがす"
    else:
        destination = Path("index.html")
        destination_label = "トップページへ"
    return f"""
<nav class="page-end-nav container screen-only" aria-label="ページの終わり">
  <a href="#page-top" data-page-top-link><span aria-hidden="true">↑</span> ページの先頭へ</a>
  <a href="{local_href(destination)}"><span aria-hidden="true">⌂</span> {destination_label}</a>
</nav>"""


def figure_dialog() -> str:
    return """
<dialog class="figure-dialog" data-figure-dialog aria-labelledby="figure-dialog-title">
  <div class="figure-dialog-panel">
    <header class="figure-dialog-header">
      <h2 id="figure-dialog-title" data-figure-dialog-title>図を大きく見る</h2>
      <button class="figure-dialog-close" type="button" data-figure-close>
        <span aria-hidden="true">×</span><span>閉じる</span>
      </button>
    </header>
    <div class="figure-dialog-viewport" data-figure-dialog-viewport>
      <img data-figure-dialog-image alt="">
    </div>
    <footer class="figure-dialog-footer">
      <p>大きな図は上下左右にスクロールできます。</p>
      <a data-figure-original target="_blank" rel="noopener">SVGを別のタブで開く</a>
    </footer>
  </div>
</dialog>"""


def breadcrumbs(current: Path, items: list[tuple[str, Path | None]]) -> str:
    rendered: list[str] = []
    for label, target in items:
        if target is None:
            rendered.append(f'<li aria-current="page">{html.escape(label)}</li>')
        else:
            rendered.append(f'<li><a href="{rel_href(current, target)}">{html.escape(label)}</a></li>')
    return (
        '<nav class="breadcrumb container" aria-label="パンくずリスト"><ol>'
        + "".join(rendered)
        + "</ol></nav>"
    )


def public_url(path: Path) -> str:
    relative = path.as_posix()
    if relative == "index.html":
        relative = ""
    elif relative.endswith("/index.html"):
        relative = relative[: -len("index.html")]
    return urllib.parse.urljoin(BUILD_CONTEXT["base_url"], relative)


def public_path_href(path: Path) -> str:
    base_path = urllib.parse.urlsplit(BUILD_CONTEXT["base_url"]).path
    return posixpath.join(base_path.rstrip("/") or "/", path.as_posix()).replace("//", "/")


def page(
    current: Path,
    title: str,
    description: str,
    body: str,
    crumb_items: list[tuple[str, Path | None]],
    page_class: str,
    source_doc: Doc | None = None,
    robots: str = "index, follow",
    canonical: bool = True,
    base_path_links: bool = False,
) -> str:
    source_attrs = (
        f' data-source-sha256="{source_doc.sha256}"'
        f' data-source-file="{html.escape(source_doc.rel.as_posix(), quote=True)}"'
        if source_doc
        else ""
    )
    local_href = (
        public_path_href
        if base_path_links
        else lambda target: rel_href(current, target)
    )
    search_script = (
        f'  <script src="{local_href(Path("_assets/search-index.js"))}" defer></script>\n'
        if page_class == "page-browse"
        else ""
    )
    full_title = f"{title}｜ManabiGrid 展示版"
    canonical_url = public_url(current)
    canonical_tag = (
        f'  <link rel="canonical" href="{html.escape(canonical_url, quote=True)}">\n'
        if canonical
        else ""
    )
    google_verification_tag = (
        '  <meta name="google-site-verification" '
        f'content="{html.escape(SITE_CONFIG["google_site_verification"], quote=True)}">\n'
        if current == Path("index.html")
        else ""
    )
    dialog = figure_dialog() if "data-figure-open" in body else ""
    has_rating = bool(SITE_CONFIG.get("rating_endpoint")) and (
        "data-rating-unit=" in body or "data-rating-count-unit=" in body
    )
    connect_source = (
        SITE_CONFIG["rating_endpoint"] + " https://script.googleusercontent.com"
        if has_rating else "'none'"
    )
    rating_style = (
        f'  <link rel="stylesheet" href="{local_href(Path("_assets/rating.css"))}">\n'
        if has_rating else ""
    )
    rating_script = (
        f'  <script src="{local_href(Path("_assets/rating.js"))}" defer></script>\n'
        if has_rating else ""
    )
    return f"""<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src {connect_source}; object-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'">
  <meta name="color-scheme" content="light dark">
  <meta name="theme-color" content="#ffffff" data-theme-color>
  <meta name="description" content="{html.escape(description, quote=True)}">
  <meta name="robots" content="{html.escape(robots, quote=True)}">
{google_verification_tag}  <meta property="og:locale" content="ja_JP">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="ManabiGrid 展示版">
  <meta property="og:title" content="{html.escape(full_title, quote=True)}">
  <meta property="og:description" content="{html.escape(description, quote=True)}">
  <meta property="og:url" content="{html.escape(canonical_url, quote=True)}">
  <meta property="og:image" content="{html.escape(BUILD_CONTEXT['og_image_url'], quote=True)}">
  <meta property="og:image:width" content="2172">
  <meta property="og:image:height" content="724">
  <meta property="og:image:alt" content="まなびグリッドの名称と、学び直しの道筋を表した教材プロジェクトのバナー">
  <meta name="twitter:card" content="summary_large_image">
  <title>{html.escape(full_title)}</title>
{canonical_tag}  <link rel="icon" type="image/svg+xml" href="{local_href(Path("_assets/favicon.svg"))}">
  <script src="{local_href(Path("_assets/theme.js"))}"></script>
  <link rel="stylesheet" href="{local_href(Path("_assets/site.css"))}">
{rating_style}</head>
<body id="page-top" class="{page_class}"{source_attrs}>
  <a class="skip-link" href="#main-content">本文へ移動</a>
  <header class="site-header">
    <div class="site-nav container">
      <div class="brand"><a class="brand-link" href="{local_href(Path("index.html"))}"><span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></span><span>まなびグリッド<small>ManabiGrid</small></span></a></div>
      <nav class="site-links" aria-label="サイト内"><a href="{local_href(Path("browse/index.html"))}">教材をさがす</a><a href="{local_href(Path("progress/index.html"))}">進捗一覧</a></nav>
      <label class="theme-control"><span class="theme-control-label">表示</span><select data-theme-select aria-label="表示テーマ"><option value="system">自動</option><option value="light">明るい</option><option value="dark">暗い</option></select></label>
    </div>
  </header>
  {breadcrumbs(current, crumb_items)}
  <main id="main-content" class="page-shell" tabindex="-1"{source_attrs}>{body}
{page_end_nav(current, local_href)}</main>
{footer()}
{dialog}
{search_script}  <script src="{local_href(Path("_assets/site.js"))}" defer></script>
{rating_script}</body>
</html>
"""


def kind_label(kind: str) -> str:
    return {
        "lesson": "レッスン",
        "answer": "解答",
        "teacher": "指導・制作資料",
        "overview": "案内・設計図",
        "reference": "制作資料",
        "progress": "進捗一覧",
    }[kind]


def answer_target(lesson: Doc, unit: Unit) -> Path | None:
    raw = lesson.path.read_text(encoding="utf-8")
    _, _, metadata = strip_frontmatter(raw)
    candidates: list[str] = []
    candidates += re.findall(r"\[解答[^\]]*\]\(([^)]+\.md)\)", raw)
    candidates += re.findall(r"対応解答[：:]\s*`?([^`\s)]+\.md)", raw)
    if metadata.get("answers_file"):
        candidates.append(metadata["answers_file"])
    if lesson.path.name == "student_textbook_print.md":
        candidates.append("answer_key_supplement.md")
    for candidate in candidates:
        path = (lesson.path.parent / candidate.split("#", 1)[0]).resolve()
        for doc in unit.answers:
            if doc.path.resolve() == path:
                return doc.output
    # 正本の明示リンクが正。fallbackは解答が1件しかない特殊パッケージだけ。
    if len(unit.answers) == 1:
        return unit.answers[0].output
    return None


def assign_answers(units: dict[str, Unit]) -> None:
    for unit in units.values():
        for lesson in unit.lessons:
            lesson.answer_target = answer_target(lesson, unit)


def unit_sort(unit: Unit) -> tuple[object, ...]:
    order = SUBJECT_UNIT_ORDER.get(unit.subject, [])
    if unit.slug in order:
        return (0, order.index(unit.slug))
    return (1, natural_key(unit.slug))


def lessons_nav(current: Path, unit: Unit, doc: Doc) -> str:
    lessons = unit.lessons
    index = lessons.index(doc)
    previous = lessons[index - 1] if index else None
    following = lessons[index + 1] if index + 1 < len(lessons) else None
    previous_html = (
        f'<a class="lesson-nav-prev" href="{rel_href(current, previous.output)}">'
        f"<span>前のレッスン</span>{html.escape(previous.title)}</a>"
        if previous
        else '<span class="lesson-nav-spacer" aria-hidden="true"></span>'
    )
    next_html = (
        f'<a class="lesson-nav-next" href="{rel_href(current, following.output)}">'
        f"<span>次のレッスン</span>{html.escape(following.title)}</a>"
        if following
        else '<span class="lesson-nav-spacer" aria-hidden="true"></span>'
    )
    return (
        '<nav class="lesson-nav" aria-label="レッスン間の移動">'
        + previous_html
        + f'<a class="lesson-nav-unit" href="{rel_href(current, Path("units") / unit.slug / "index.html")}">単元の目次</a>'
        + next_html
        + "</nav>"
    )


def toc(current: Path, headings: list[tuple[int, str, str]]) -> str:
    section_headings = [item for item in headings if item[0] == 2]
    long_page = len(section_headings) >= 7
    useful = section_headings if long_page else [item for item in headings if item[0] >= 2]
    if not useful:
        return ""
    links = "".join(
        f'<li><a data-section-link="{html.escape(anchor, quote=True)}" href="{rel_href(current, current, anchor)}">{html.escape(title)}</a></li>'
        for _, title, anchor in useful[:30]
    )
    long_class = " toc-long" if long_page else ""
    return f'<nav class="toc{long_class}" aria-label="このページの目次"><h2>このページ</h2><ol>{links}</ol></nav>'


def mobile_section_nav(current: Path, headings: list[tuple[int, str, str]]) -> str:
    sections = [item for item in headings if item[0] == 2]
    if len(sections) < 5:
        return ""
    links = "".join(
        f'<li><a data-section-link="{html.escape(anchor, quote=True)}" href="{rel_href(current, current, anchor)}">{html.escape(title)}</a></li>'
        for _, title, anchor in sections[:30]
    )
    return (
        '<details class="mobile-section-nav"><summary><span>このページの目次</span>'
        '<span class="disclosure-label is-closed" aria-hidden="true">開く</span>'
        '<span class="disclosure-label is-open" aria-hidden="true">閉じる</span></summary>'
        f'<nav aria-label="長いページの節一覧"><ol>{links}</ol></nav></details>'
    )


def lesson_title_markup(title: str) -> str:
    parts = re.split(r"\s*——\s*", title, maxsplit=1)
    if len(parts) == 1:
        return f'<span class="lesson-title-main">{html.escape(title)}</span>'
    return (
        f'<span class="lesson-title-main">{html.escape(parts[0])}</span>'
        f'<span class="lesson-title-sub">{html.escape(parts[1])}</span>'
    )


def lesson_provenance(doc: Doc) -> str:
    commit = BUILD_CONTEXT["commit"]
    source_url = f"{REPO_URL}/blob/{commit}/{urllib.parse.quote(doc.rel.as_posix())}"
    return f"""
<aside class="lesson-provenance" aria-labelledby="lesson-provenance-title">
  <h2 id="lesson-provenance-title">この教材の来歴</h2>
  <p>{external(source_url, "正本Markdownを固定コミットで見る")}</p>
  <p>誤りや分かりにくい所は、{external(ISSUE_URL, "GitHub Issue")}または{external(FORM_URL, "おたよりフォーム")}で知らせられます。個人情報は書かないでください。</p>
</aside>"""


def rating_count(unit_id: str) -> str:
    if not SITE_CONFIG.get("rating_endpoint"):
        return ""
    if not re.fullmatch(r"[a-z0-9-]{3,80}", unit_id):
        raise BuildError("評価対象の単元IDが不正です")
    return (
        '<p class="rating-count" data-rating-count-unit="'
        + html.escape(unit_id, quote=True)
        + '" hidden></p>'
    )


def lesson_rating(doc: Doc, unit: Unit) -> str:
    if not SITE_CONFIG.get("rating_endpoint"):
        return ""
    number = unit.lessons.index(doc) + 1
    if number > 99:
        raise BuildError("評価対象のレッスン番号が2桁を超えています")
    return (
        '<section class="lesson-rating" data-rating-unit="'
        + html.escape(unit.slug, quote=True)
        + f'" data-rating-lesson="L{number:02}" data-rating-feedback-url="'
        + html.escape(FORM_URL, quote=True)
        + '" hidden aria-labelledby="lesson-rating-title"></section>'
        + rating_count(unit.slug)
    )


def link_diagnostic_unit_mentions(
    rendered: str,
    current: Path,
    units: dict[str, Unit],
) -> str:
    """Link unit-name text nodes without touching source Markdown or existing links."""
    replacements: list[tuple[str, str]] = []
    for slug in MATH3_ORDER:
        if slug.endswith(("-diagnostic", "-appendix")) or slug not in units:
            continue
        title = units[slug].title
        match = re.search(r"「(.+?)」", title)
        label = match.group(1) if match else title
        replacements.append(
            (label, rel_href(current, Path("units") / slug / "index.html"))
        )
        # The source diagnostic table also uses these short, unambiguous unit
        # names.  Link them at build time without changing the source wording.
        if slug.endswith("-inscribed-angle"):
            replacements.append(("円周角", rel_href(current, Path("units") / slug / "index.html")))
        elif slug.endswith("-pythagorean-theorem"):
            replacements.append(("三平方", rel_href(current, Path("units") / slug / "index.html")))
    replacements.sort(key=lambda item: len(item[0]), reverse=True)
    href_by_label = dict(replacements)
    label_pattern = re.compile("|".join(re.escape(label) for label, _ in replacements))

    def link_table(match: re.Match[str]) -> str:
        parts = re.split(r"(<[^>]+>)", match.group(0))
        anchor_depth = 0
        for index, part in enumerate(parts):
            if part.startswith("<"):
                if re.match(r"<a\b", part, re.IGNORECASE):
                    anchor_depth += 1
                elif re.match(r"</a\b", part, re.IGNORECASE):
                    anchor_depth = max(0, anchor_depth - 1)
                continue
            if anchor_depth:
                continue
            part = label_pattern.sub(
                lambda label_match: (
                    f'<a class="unit-inline-link" href="{href_by_label[label_match.group(0)]}">'
                    f'{html.escape(label_match.group(0))}</a>'
                ),
                part,
            )
            parts[index] = part
        return "".join(parts)

    return re.sub(
        r"<table\b.*?</table>",
        link_table,
        rendered,
        flags=re.IGNORECASE | re.DOTALL,
    )


def doc_crumbs(doc: Doc, units: dict[str, Unit]) -> list[tuple[str, Path | None]]:
    items: list[tuple[str, Path | None]] = [("トップ", Path("index.html"))]
    if doc.kind == "progress":
        return items + [("進捗一覧", None)]
    items.append(("教材をさがす", Path("browse/index.html")))
    if doc.subject:
        items.append((SUBJECTS[doc.subject][0], Path("subjects") / doc.subject / "index.html"))
    if doc.unit:
        items.append((units[doc.unit].title, Path("units") / doc.unit / "index.html"))
    items.append((doc.title, None))
    return items


def doc_body(doc: Doc, rendered: str, units: dict[str, Unit]) -> str:
    github_url = f"{REPO_URL}/blob/{BUILD_CONTEXT['commit']}/{urllib.parse.quote(doc.rel.as_posix())}"
    source_h1 = doc.headings[0][2] if doc.headings and doc.headings[0][0] == 1 else "document-title"
    context = kind_label(doc.kind)
    status = ""
    lesson_position = ""
    if doc.unit:
        unit = units[doc.unit]
        context = f"{SUBJECTS[unit.subject][0]} ／ {unit.title}"
        status = f'<span class="status-chip">{html.escape(unit.status)}</span>'
        if doc.kind == "lesson":
            lesson_number = unit.lessons.index(doc) + 1
            long_sections = [
                title
                for level, title, _anchor in doc.headings
                if level == 2 and re.match(r"L\d+\b", title)
            ]
            if len(long_sections) >= 2:
                lesson_position = (
                    '<p class="lesson-position" aria-label="ページ内の節数">'
                    f"SECTIONS <strong>{len(long_sections):02}</strong></p>"
                )
            else:
                lesson_position = (
                    '<p class="lesson-position" aria-label="単元内の位置">'
                    f"LESSON <strong>{lesson_number:02}</strong> / {len(unit.lessons):02}</p>"
                )
    header = f"""
<header id="top" class="lesson-header container">
  <p class="lesson-kicker"><span class="doc-kind">{kind_label(doc.kind)}</span><span>{html.escape(context)}</span>{status}</p>
  <h1 id="{html.escape(source_h1, quote=True)}">{lesson_title_markup(doc.title)}</h1>
  <details class="lesson-meta"><summary>教材情報と正本</summary><p><code>{html.escape(doc.rel.as_posix())}</code></p><p>{external(github_url, "正本をGitHubで見る")}</p></details>
</header>"""
    diagnostic_start = ""
    if doc.rel.name == "diagnostic.md" and doc.unit:
        start_anchor = next(
            (anchor for level, title, anchor in doc.headings if level == 2 and title.startswith("段1 ")),
            "",
        )
        if start_anchor:
            estimated_time = units[doc.unit].estimated_time or "30〜45分"
            diagnostic_start = (
                '<aside class="container diagnostic-start" aria-label="診断を始める前の準備">'
                '<p><strong>紙と筆記具を用意。</strong>'
                f'目安は{html.escape(estimated_time)}。下の使い方を確認し、Q1から順に進みます。</p>'
                f'<a class="button button-secondary" href="{rel_href(doc.output, doc.output, start_anchor)}">Q1へ進む</a>'
                '</aside>'
            )
    review_state_notice = ""
    if doc.unit:
        registry_status = units[doc.unit].status
        source_text = doc.path.read_text(encoding="utf-8")
        if has_review_state_conflict(source_text, registry_status):
            review_state_notice = (
                '<aside class="container notice review-state-conflict" role="note">'
                '<strong>教材状態の表記に差があります。</strong>'
                f'正本の進捗レジストリは「{html.escape(registry_status)}」ですが、'
                'この本文には作成時の「候補ドラフト」注記が残っています。'
                '本文は変更せず掲載しています。利用時は候補ドラフトとして扱ってください。'
                '</aside>'
            )
    answer_link = ""
    if doc.answer_target:
        answer_link = (
            f'<a class="answer-link" href="{rel_href(doc.output, doc.answer_target)}">'
            "<span>自分で考えてから</span><strong>答えを見る</strong></a>"
        )
    notice = ""
    if doc.kind in {"teacher", "reference"}:
        notice = (
            '<div class="container notice" role="note"><strong>制作資料です。</strong>'
            "生徒向けの学習本文ではなく、指導・設計・図版来歴の記録です。</div>"
        )
    article_class = "lesson-body" + (" answer-page" if doc.kind == "answer" else "")
    if doc.kind == "lesson" and doc.unit:
        unit = units[doc.unit]
        return (
            header
            + diagnostic_start
            + review_state_notice
            + '<div class="container lesson-layout">'
            + f'<aside class="lesson-sidebar" aria-label="レッスンの現在位置と目次">{lesson_position}{toc(doc.output, doc.headings)}</aside>'
            + f'<article class="lesson-main {article_class}">{mobile_section_nav(doc.output, doc.headings)}{rendered}{answer_link}{lesson_rating(doc, unit)}{lesson_provenance(doc)}{lessons_nav(doc.output, unit, doc)}</article>'
            + "</div>"
        )
    return header + diagnostic_start + review_state_notice + notice + f'<article class="container {article_class}">{rendered}</article>'


def math3_position(slug: str) -> str | None:
    if slug == "jhs-math-3-diagnostic":
        return "00"
    if slug == "jhs-math-3-appendix":
        return "REF"
    learning_order = [
        item
        for item in MATH3_ORDER
        if item not in {"jhs-math-3-diagnostic", "jhs-math-3-appendix"}
    ]
    if slug in learning_order:
        return f"{learning_order.index(slug) + 1:02}"
    return None


def unit_card(
    current: Path,
    unit: Unit,
    featured: bool = False,
    sequence: str | None = None,
) -> str:
    search = f"{unit.title} {unit.slug} {SUBJECTS[unit.subject][0]}".casefold()
    extra = ""
    if unit.slug.endswith("-diagnostic"):
        extra = '<span class="unit-type">診断テスト・試行版</span>'
    elif unit.slug.endswith("-appendix"):
        extra = '<span class="unit-type">巻末資料</span>'
    status = "" if featured else f'<span class="status-chip">{html.escape(unit.status)}</span>'
    unit_id = "" if featured else f'<p class="unit-id">{html.escape(unit.slug)}</p>'
    sequence_html = (
        f'<span class="unit-sequence" aria-hidden="true">{html.escape(sequence)}</span>'
        if sequence
        else ""
    )
    practical_meta = f"{len(unit.lessons)}レッスン"
    if unit.estimated_time:
        practical_meta += f"・目安 {unit.estimated_time}"
    return f"""
<article class="unit-card{' featured' if featured else ''}" data-search-item data-search="{html.escape(search, quote=True)}">
  {sequence_html}<div class="unit-card-body"><div class="unit-card-top">{extra}{status}</div>
  <h3><a href="{rel_href(current, Path("units") / unit.slug / "index.html")}">{html.escape(unit.title)}</a></h3>
  <p>{html.escape(practical_meta)}</p>{unit_id}</div>
</article>"""


def update_entry_html(entry: UpdateEntry, compact: bool = False) -> str:
    categories = "".join(
        f'<span class="update-kind">{html.escape(label)}</span>'
        for label in entry.categories
    )
    technical = (
        ""
        if compact
        else f'<p class="update-technical"><code>{entry.commit[:7]}</code> ・ 公開表示に関わるファイル {len(entry.paths)}件</p>'
    )
    return f"""
<article class="update-entry{' is-compact' if compact else ''}" data-update-commit="{entry.commit}">
  <div class="update-entry-meta"><time datetime="{entry.date}">{entry.date.replace('-', '.')}</time><span class="update-kinds">{categories}</span></div>
  <h3>{html.escape(entry.title)}</h3>
  {technical}<p class="update-link">{external(f'{REPO_URL}/commit/{entry.commit}', 'GitHubで変更内容を見る')}</p>
</article>"""


def updates_body(entries: Sequence[UpdateEntry]) -> str:
    current = Path("updates/index.html")
    items = "".join(f"<li>{update_entry_html(entry)}</li>" for entry in entries)
    snapshot = BUILD_CONTEXT["commit"]
    return f"""
<section class="container unit-hero updates-hero">
  <p class="eyebrow">CHANGELOG / FROM GITHUB</p>
  <h1 id="updates-title">更新履歴</h1>
  <p>この展示の内容に関わる、正本GitHubの更新を新しい順に並べています。教材、図版、進捗、案内の変更が対象です。</p>
  <p class="updates-snapshot">いま表示しているのは {external(f'{REPO_URL}/tree/{snapshot}', f'正本コミット {snapshot[:7]}')} までのスナップショットです。</p>
</section>
<section class="container updates-section" aria-labelledby="updates-list-title">
  <header class="section-head"><div><p class="eyebrow">LATEST {len(entries)}</p><h2 id="updates-list-title">正本から届いた更新</h2></div><p>技術用スクリプトだけの変更は省き、表示に影響する更新を最大50件掲載します。</p></header>
  <ol class="updates-list" role="list">{items}</ol>
</section>
<aside class="container updates-method" aria-labelledby="updates-method-title">
  <p class="eyebrow">HOW IT WORKS</p><h2 id="updates-method-title">更新は自動で届きます</h2>
  <p>このページはサイト生成時に正本のGit履歴から作られます。正本が更新されると、GitHub Actionsが定期確認し、全検査を通った静的サイトだけを公開します。閲覧中に外部APIへ接続したり、行動を記録したりはしません。</p>
  <a class="text-link" href="{rel_href(current, Path('about/index.html'))}">GitHubとの関係をくわしく見る</a>
</aside>"""


def curriculum_status_summary(
    counts: Counter[str], allowed_statuses: Sequence[str]
) -> str:
    parts = [f"{status} {counts[status]}" for status in allowed_statuses if counts[status]]
    return "、".join(parts)


def curriculum_package_for_item(
    item: CurriculumItem, units: dict[str, Unit]
) -> Unit | None:
    candidates = [
        unit
        for unit in units.values()
        if item.item_id == unit.slug or item.item_id.startswith(unit.slug + "--")
    ]
    if not candidates:
        return None
    longest = max(len(unit.slug) for unit in candidates)
    matches = [unit for unit in candidates if len(unit.slug) == longest]
    if len(matches) != 1:
        raise BuildError(f"単元と教材パッケージの対応が曖昧です: {item.item_id}")
    return matches[0]


def validate_material_curriculum_alignment(
    units: dict[str, Unit], curriculum_items: Sequence[CurriculumItem]
) -> None:
    """Every real package must be backed by a canonical unit or module row."""
    for unit in units.values():
        matches = [
            item
            for item in curriculum_items
            if item.item_id == unit.slug or item.item_id.startswith(unit.slug + "--")
        ]
        if not matches:
            raise BuildError(f"教材パッケージがPROGRESS_INDEXに対応しません: {unit.slug}")
        if all(item.status in {"未着手", "調査済"} for item in matches):
            raise BuildError(
                f"教材実体があるのにPROGRESS_INDEXが本文前の状態だけです: {unit.slug}"
            )


def curriculum_family_card(
    current: Path,
    family: CurriculumFamily,
) -> str:
    spec = family.spec
    target = Path("curriculum") / spec.slug / "index.html"
    available = family.availability == "available"
    state_label = "教材あり" if available else "準備中"
    material_links = ""
    if available:
        links = "".join(
            f'<li><a href="{rel_href(current, Path("subjects") / subject / "index.html")}">{html.escape(SUBJECTS[subject][0])}</a></li>'
            for subject in family.material_subjects
        )
        material_links = (
            '<div class="curriculum-material-links"><span>いま読める入口</span>'
            f'<ul role="list">{links}</ul></div>'
        )
        availability_text = (
            f"{family.package_count}パッケージ・レッスン／本文{family.lesson_page_count}ページを掲載"
        )
    else:
        availability_text = "このサイトで読める教材は、まだありません"
    aria = (
        f"{spec.label}の学習グリッドを開く。進捗表に{len(family.items)}単元、"
        + (
            f"{family.package_count}パッケージ掲載"
            if available
            else "教材は準備中"
        )
    )
    material_block = f"\n    {material_links}" if material_links else ""
    return f"""
<li class="curriculum-grid-item is-{family.availability}" data-family="{spec.slug}" data-unit-count="{len(family.items)}" data-package-count="{family.package_count}" data-lesson-page-count="{family.lesson_page_count}" data-availability="{family.availability}">
  <article>
    <div class="curriculum-card-top"><span class="curriculum-school">{html.escape(spec.school)}</span><span class="curriculum-availability">{state_label}</span></div>
    <h3><a href="{rel_href(current, target)}" aria-label="{html.escape(aria, quote=True)}">{html.escape(spec.subject)}</a></h3>
    <p class="curriculum-count">進捗表に<strong>{len(family.items)}単元</strong></p>
    <p class="curriculum-availability-text">{availability_text}</p>{material_block}
    <a class="curriculum-open" href="{rel_href(current, target)}" aria-label="{html.escape(spec.label, quote=True)}の単元の全体像を見る">単元の全体像を見る <span aria-hidden="true">→</span></a>
  </article>
</li>"""


def curriculum_grid_markup(
    current: Path,
    families: Sequence[CurriculumFamily],
) -> str:
    return "".join(
        curriculum_family_card(current, family) for family in families
    )


def curriculum_family_body(
    family: CurriculumFamily,
    units: dict[str, Unit],
    allowed_statuses: Sequence[str],
) -> str:
    current = Path("curriculum") / family.spec.slug / "index.html"
    available = family.availability == "available"
    state_label = "教材あり" if available else "準備中"
    status_summary = curriculum_status_summary(family.status_counts, allowed_statuses)
    if available:
        subject_cards = "".join(
            f'<li><a href="{rel_href(current, Path("subjects") / subject / "index.html")}"><strong>{html.escape(SUBJECTS[subject][0])}</strong><span>{len(subject_units(units, subject))}パッケージ</span></a></li>'
            for subject in family.material_subjects
        )
        availability_section = f"""
<section class="container curriculum-available" aria-labelledby="available-materials-title">
  <header class="section-head"><div><p class="eyebrow">READ NOW</p><h2 id="available-materials-title">いま読める教材</h2></div><p>{family.package_count}パッケージ、レッスン・本文{family.lesson_page_count}ページを掲載しています。</p></header>
  <ul class="curriculum-material-entrances" role="list">{subject_cards}</ul>
</section>"""
    else:
        availability_section = f"""
<section class="container curriculum-preparing-note" aria-labelledby="preparing-note-title">
  <p class="eyebrow">NOT YET PUBLISHED</p><h2 id="preparing-note-title">教材は準備中です</h2>
  <p>正本の進捗表には{len(family.items)}単元が登録されていますが、このサイトで読める教材本文はまだありません。完成時期や制作中であることを示す表示ではありません。</p>
</section>"""

    grade_groups: dict[str, list[CurriculumItem]] = defaultdict(list)
    for item in family.items:
        grade_groups[item.grade].append(item)
    details = ""
    for grade, items in grade_groups.items():
        item_counts = Counter(item.status for item in items)
        rows = "".join(
            curriculum_item_row(current, item, units) for item in items
        )
        details += f"""
<details class="curriculum-track">
  <summary><span><strong>{html.escape(grade)}</strong><small>{len(items)}単元</small></span><span class="track-status-summary">{html.escape(curriculum_status_summary(item_counts, allowed_statuses))}</span></summary>
  <ol class="curriculum-unit-list">{rows}</ol>
</details>"""
    return f"""
<section class="container unit-hero curriculum-hero">
  <p class="eyebrow">CURRICULUM / {html.escape(family.spec.school.upper())}</p>
  <div class="curriculum-title-row"><h1>{html.escape(family.spec.label)}</h1><span class="curriculum-availability is-{family.availability}">{state_label}</span></div>
  <p>正本の進捗表にある{len(family.items)}単元を、学校段階・学年ごとに並べています。教材の掲載有無と制作工程の状態は別の情報です。</p>
  <p class="curriculum-hero-meta">正本の状態: {html.escape(status_summary)}</p>
</section>
{availability_section}
<section class="container curriculum-skeleton" aria-labelledby="curriculum-skeleton-title">
  <header class="section-head"><div><p class="eyebrow">REGISTERED UNITS</p><h2 id="curriculum-skeleton-title">単元の骨格</h2></div><p>単元名・ID・状態は <code>curriculum/PROGRESS_INDEX.md</code> から生成しています。</p></header>
  <div class="curriculum-tracks">{details}</div>
  <p class="curriculum-progress-link"><a class="button button-secondary" href="{rel_href(current, Path('progress/index.html'))}">進捗一覧で詳しく見る</a></p>
</section>"""


def curriculum_item_row(
    current: Path,
    item: CurriculumItem,
    units: dict[str, Unit],
    *,
    show_grade: bool = False,
) -> str:
    package = curriculum_package_for_item(item, units)
    link = (
        f'<a class="curriculum-unit-link" href="{rel_href(current, Path("units") / package.slug / "index.html")}">教材を読む</a>'
        if package
        else '<span class="curriculum-unit-pending">準備中</span>'
    )
    grade = (
        f'<span class="curriculum-unit-grade">{html.escape(item.grade)}</span>'
        if show_grade
        else ""
    )
    return f"""
<li data-curriculum-id="{html.escape(item.item_id, quote=True)}" data-status="{html.escape(item.status, quote=True)}" data-material="{'available' if package else 'preparing'}">
  <div><strong>{html.escape(item.title)}</strong>{grade}<code>{html.escape(item.item_id)}</code></div>
  <div class="curriculum-unit-state"><span class="status-chip">{html.escape(item.status)}</span>{link}</div>
</li>"""


def curriculum_index_body(
    families: Sequence[CurriculumFamily],
    modules: Sequence[CurriculumItem],
) -> str:
    current = Path("curriculum/index.html")
    available = sum(family.availability == "available" for family in families)
    preparing = len(families) - available
    total_units = sum(len(family.items) for family in families)
    return f"""
<section class="container unit-hero curriculum-index-hero">
  <p class="eyebrow">LEARNING GRID / {len(families)} ENTRANCES</p>
  <h1>中学・高校の学習グリッド</h1>
  <p>正本の進捗表にある5教科を、中学と高校に分けた全体図です。{available}入口には読める教材があり、{preparing}入口は単元の骨格を先に示しています。</p>
</section>
<section class="container curriculum-grid-section" aria-labelledby="curriculum-grid-title">
  <header class="section-head"><div><p class="eyebrow">CURRICULUM</p><h2 id="curriculum-grid-title">{len(families)}の教科入口</h2></div><p>「準備中」は、進捗表に登録済みで、このサイトの教材本文がまだ0件という意味です。</p></header>
  <ul class="curriculum-grid" role="list">{curriculum_grid_markup(current, families)}</ul>
</section>
<aside class="container curriculum-modules-note">
  <p class="eyebrow">DIAGNOSTIC / APPENDIX</p><h2>診断・巻末資料など</h2>
  <p>公開コア{total_units}単元とは別に、正本には{len(modules)}件の科目モジュールが登録されています。</p>
  <a class="text-link" href="{rel_href(current, Path('curriculum/modules/index.html'))}">モジュールの骨格を見る</a>
</aside>"""


def curriculum_modules_body(
    modules: Sequence[CurriculumItem], units: dict[str, Unit], allowed_statuses: Sequence[str]
) -> str:
    current = Path("curriculum/modules/index.html")
    subject_groups: dict[str, list[CurriculumItem]] = defaultdict(list)
    for item in modules:
        subject_groups[item.subject].append(item)
    sections = ""
    for subject in ("数学", "英語", "国語", "理科", "社会"):
        items = subject_groups.get(subject, [])
        if not items:
            continue
        rows = "".join(
            curriculum_item_row(current, item, units, show_grade=True)
            for item in items
        )
        sections += f"""
<details class="curriculum-track">
  <summary><span><strong>{subject}</strong><small>{len(items)}件</small></span><span class="track-status-summary">{html.escape(curriculum_status_summary(Counter(item.status for item in items), allowed_statuses))}</span></summary>
  <ol class="curriculum-unit-list">{rows}</ol>
</details>"""
    return f"""
<section class="container unit-hero curriculum-hero">
  <p class="eyebrow">DIAGNOSTIC / APPENDIX</p><h1>診断・巻末資料など</h1>
  <p>公開コア単元とは別枠の{len(modules)}件です。名称・学校段階・状態を正本の進捗表から表示します。</p>
</section>
<section class="container curriculum-skeleton" aria-labelledby="module-skeleton-title">
  <header class="section-head"><div><p class="eyebrow">REGISTERED MODULES</p><h2 id="module-skeleton-title">モジュールの骨格</h2></div><p>教材本文が実在する項目だけ「教材を読む」へつながります。</p></header>
  <div class="curriculum-tracks">{sections}</div>
</section>"""


def subject_learning_grid_item(
    current: Path, subject: str, units: dict[str, Unit]
) -> str:
    """Render one subject entrance from the current canonical package registry."""
    label = SUBJECTS[subject][0]
    packages = subject_units(units, subject)
    package_count = len(packages)
    lesson_page_count = sum(len(unit.lessons) for unit in packages)
    slots = "".join(
        '<span class="learning-grid-slot" aria-hidden="true"></span>'
        for _ in packages
    )
    target = Path("subjects") / subject / "index.html"
    accessible_label = (
        f"{label}を開く。{package_count}パッケージ、"
        f"レッスン・本文{lesson_page_count}ページ"
    )
    return f"""
<li class="learning-grid-item" data-subject="{html.escape(subject, quote=True)}" data-package-count="{package_count}" data-lesson-page-count="{lesson_page_count}">
  <a href="{rel_href(current, target)}" aria-label="{html.escape(accessible_label, quote=True)}">
    <span class="learning-grid-heading"><strong>{html.escape(label)}</strong></span>
    <span class="learning-grid-stats">{package_count}パッケージ<br>レッスン・本文 {lesson_page_count}ページ</span>
    <span class="learning-grid-slots" aria-hidden="true">{slots}</span>
    <span class="learning-grid-open">開く <span aria-hidden="true">→</span></span>
  </a>
</li>"""


def home_body(
    units: dict[str, Unit],
    updates: Sequence[UpdateEntry],
    curriculum_families: Sequence[CurriculumFamily],
) -> str:
    current = Path("index.html")
    ordered_subjects = sorted(SUBJECTS, key=lambda subject: SUBJECTS[subject][1])
    package_count = sum(len(subject_units(units, subject)) for subject in ordered_subjects)
    curriculum_entry_count = len(curriculum_families)
    available_family_count = sum(
        family.availability == "available" for family in curriculum_families
    )
    preparing_family_count = curriculum_entry_count - available_family_count
    latest_updates = "".join(
        f"<li>{update_entry_html(entry, compact=True)}</li>" for entry in updates[:3]
    )
    return f"""
<section class="home-hero container">
  <div class="hero-copy">
    <p class="eyebrow">OPEN LEARNING / {curriculum_entry_count} CURRICULUM ENTRANCES</p>
    <h1><span class="hero-line"><span class="hero-phrase">つまずいた場所は、</span></span><span class="hero-line"><span class="hero-emphasis hero-phrase">次のスタート地点</span><span class="hero-phrase">になる。</span></span></h1>
    <p class="hero-lead">わからなくなった場所まで戻り、自分のペースで学び直せます。中学・高校{curriculum_entry_count}入口のうち、{available_family_count}入口で{package_count}パッケージを読めます。{preparing_family_count}入口は「準備中」です。登録も記録もいりません。</p>
    <div class="hero-actions"><a class="primary-action" href="#learning-grid">学習グリッドを見る</a><a class="text-link" href="{rel_href(current, Path('browse/index.html'))}">教材を検索する</a></div>
  </div>
  <aside class="start-panel" aria-labelledby="start-panel-title">
    <p class="panel-code">START / 入口を選ぶ</p><h2 id="start-panel-title">どこからはじめる？</h2>
    <ul class="start-choices" role="list">
      <li><span class="choice-label">選ぶ</span><div><strong>教科が決まっている</strong><a href="#learning-grid">中学・高校5教科の全体図へ</a></div></li>
      <li><span class="choice-label">探す</span><div><strong>言葉やつまずきから探したい</strong><a href="{rel_href(current, Path('browse/index.html'))}">教材を検索する</a></div></li>
    </ul>
    <p class="start-adult"><a href="#project-info">保護者・先生・開発者の方へ</a></p>
  </aside>
</section>
<section id="learning-grid" class="container learning-grid-section">
  <header class="section-head"><div><p class="eyebrow">LEARNING GRID / {curriculum_entry_count} ENTRANCES</p><h2>中学・高校の学習グリッド</h2></div><p>{available_family_count}入口には読める教材があり、{preparing_family_count}入口は「準備中」です。進捗表にある全教科を省かず示します。</p></header>
  <ul class="curriculum-grid" role="list">{curriculum_grid_markup(current, curriculum_families)}</ul>
  <p class="curriculum-all-link"><a class="text-link" href="{rel_href(current, Path('curriculum/index.html'))}">学習グリッドの説明と全体像を見る</a></p>
</section>
<section class="container home-updates" aria-labelledby="home-updates-title">
  <header class="section-head"><div><p class="eyebrow">LATEST FROM GITHUB</p><h2 id="home-updates-title">最近の更新</h2></div><p>正本のうち、この展示に関わる変更です。</p></header>
  <ol class="updates-list updates-list-compact" role="list">{latest_updates}</ol>
  <a class="text-link updates-all-link" href="{rel_href(current, Path('updates/index.html'))}">更新履歴をすべて見る</a>
</section>
<section id="project-info" class="container project-info">
  <div><p class="eyebrow">PROJECT</p><h2>保護者・先生・開発者の方へ</h2><p>正本のレビュー状態を進捗一覧にそのまま示し、更新のたびに検査しているオープン教材です。学校・公的機関の公式教材や公認サイトではありません。</p></div>
  <div class="project-actions"><a class="button button-secondary" href="{rel_href(current, Path("progress/index.html"))}">制作の進捗を見る</a><a class="text-link" href="{rel_href(current, Path("about/index.html"))}">このサイトとGitHubの関係</a>{external(REPO_URL, "GitHubでプロジェクトを見る")}</div>
  <p class="project-note">正本はGitHub上のMarkdownとSVGです。この展示版はfrontmatterを隠し、区切り記法を読みやすい枠へ変え、SVGをページ内に表示します。外部CDN、アクセス解析、入力フォーム、個人情報を集める機能はありません。</p>
</section>"""


def subject_units(units: dict[str, Unit], subject: str) -> list[Unit]:
    return sorted((u for u in units.values() if u.subject == subject), key=unit_sort)


def browse_body(units: dict[str, Unit]) -> str:
    current = Path("browse/index.html")
    ordered = sorted(SUBJECTS, key=lambda s: SUBJECTS[s][1])
    subjects_html = "".join(
        f'<article class="subject-card" data-search-item data-search="{html.escape(SUBJECTS[s][0].casefold(), quote=True)}">'
        f'<p class="eyebrow">{len(subject_units(units, s))}パッケージ</p>'
        f'<h3><a href="{rel_href(current, Path("subjects") / s / "index.html")}">{html.escape(SUBJECTS[s][0])}</a></h3>'
        f'<p>レッスン・本文 {sum(len(u.lessons) for u in subject_units(units, s))}ページ</p></article>'
        for s in ordered
    )
    units_html = "".join(unit_card(current, u) for s in ordered for u in subject_units(units, s))
    package_count = sum(len(subject_units(units, subject)) for subject in ordered)
    return f"""
<section class="container unit-hero"><p class="eyebrow">SUBJECT / UNIT / LESSON</p><h1>教材をさがす</h1><p>いまは{len(ordered)}つの教科・学年、{package_count}パッケージがあります。まず教科を選び、次に単元を選びます。</p></section>
<section class="container search-panel"><h2>教材の中をさがす</h2><label for="material-search">教科・単元・レッスンのタイトルや見出し</label><input id="material-search" class="search-input" type="search" data-filter-input data-content-search-input autocomplete="off" placeholder="例: 平方根、英語、湿度"><output class="filter-status" data-filter-status data-filter-unit="件" role="status" aria-live="polite">{len(ordered) + len(units)}件を表示</output><div class="content-search-results" data-content-search-results hidden><h3>本文の候補</h3><ol data-content-search-list></ol></div></section>
<section class="container catalog-section"><header class="section-head"><div><p class="eyebrow">SUBJECTS</p><h2>教科から選ぶ</h2></div></header><div class="card-grid subject-grid">{subjects_html}</div></section>
<section class="container catalog-section"><header class="section-head"><div><p class="eyebrow">ALL UNITS</p><h2>すべての単元・モジュール</h2></div></header><div class="card-grid catalog-grid">{units_html}</div><p class="empty-state" data-empty-state hidden>一致する教材がありません。検索語を短くして、もう一度ためしてください。</p></section>"""


def subject_body(subject: str, units: list[Unit], docs: list[Doc]) -> str:
    current = Path("subjects") / subject / "index.html"
    root_doc = next(
        (
            d
            for d in docs
            if d.subject == subject and d.unit is None and d.path.name == "README.md"
        ),
        None,
    )
    source_link = (
        f'<a class="text-link" href="{rel_href(current, root_doc.output)}">正本の教科案内を読む</a>'
        if root_doc
        else ""
    )
    extra = ""
    if subject == "jhs-math-3":
        unit_map = {item.slug: item for item in units}
        ordered_titles: list[str] = []
        for slug in MATH3_ORDER:
            if slug not in unit_map or slug.endswith(("-diagnostic", "-appendix")):
                continue
            title_match = re.search(r"「(.+?)」", unit_map[slug].title)
            ordered_titles.append(title_match.group(1) if title_match else unit_map[slug].title)
        extra = (
            f"<p>おすすめの順番は、{html.escape('、'.join(ordered_titles))}です。"
            "場所がわからないときは診断テストから始められます。</p>"
        )
    cards = "".join(
        unit_card(
            current,
            unit,
            subject == "jhs-math-3",
            math3_position(unit.slug) if subject == "jhs-math-3" else None,
        )
        for unit in units
    )
    return f"""
<section class="container unit-hero">
  <p class="eyebrow">SUBJECT</p><h1>{html.escape(SUBJECTS[subject][0])}</h1>
  <p>{len(units)}パッケージ、レッスン・本文 {sum(len(u.lessons) for u in units)}ページを収録しています。</p>{extra}{source_link}
</section>
<section class="container catalog-section"><header class="section-head"><div><p class="eyebrow">UNITS</p><h2>単元・資料</h2></div></header><div class="card-grid{' unit-route' if subject == 'jhs-math-3' else ' catalog-grid'}">{cards}</div></section>"""


def resource(current: Path, doc: Doc, sequence: int | None = None) -> str:
    row_class = "resource-item-numbered" if sequence is not None else "resource-item-plain"
    number = (
        f'<span class="resource-number" aria-hidden="true">{sequence:02}</span>'
        if sequence is not None
        else ""
    )
    title_markup = html.escape(doc.title)
    label_attribute = ""
    if sequence is None:
        trailing_detail = re.fullmatch(r"(.+?)(（.+）)", doc.title)
        if trailing_detail:
            title_markup = (
                f"{html.escape(trailing_detail.group(1))}"
                '<span class="resource-detail" aria-hidden="true">'
                f"{html.escape(trailing_detail.group(2))}</span>"
            )
            label_attribute = (
                f' aria-label="{html.escape(doc.title, quote=True)}"'
            )
    return (
        f'<li class="{row_class}">{number}<div><a href="{rel_href(current, doc.output)}"'
        f"{label_attribute}>{title_markup}</a>"
        f'<span class="doc-kind">{kind_label(doc.kind)}</span></div></li>'
    )


def unit_body(unit: Unit) -> str:
    current = Path("units") / unit.slug / "index.html"
    special = ""
    if unit.slug.endswith("-diagnostic"):
        special = (
            '<div class="notice" role="note"><strong>試行版です。</strong>'
            "難しさと判定基準は実利用データによる調整前です。結果は目安にしてください。</div>"
        )
    elif unit.slug.endswith("-appendix"):
        special = '<div class="notice" role="note">用語集と図版来歴を確認できる巻末資料です。</div>'
    lessons = "".join(resource(current, d, index) for index, d in enumerate(unit.lessons, start=1))
    answers = "".join(resource(current, d) for d in unit.answers)
    other = "".join(
        resource(current, d) for d in unit.docs if d.kind not in {"lesson", "answer"}
    )
    start_link = ""
    if unit.lessons:
        start_label = "診断を始める" if unit.slug.endswith("-diagnostic") else "最初のレッスンから始める"
        start_link = (
            f'<a class="primary-action unit-start" href="{rel_href(current, unit.lessons[0].output)}">'
            f"{start_label}</a>"
        )
    return f"""
<section class="container unit-hero">
  <p class="eyebrow">{html.escape(SUBJECTS[unit.subject][0])} / UNIT</p>
  <h1>{html.escape(unit.title)}</h1><p>{len(unit.lessons)}レッスン{'・目安 ' + html.escape(unit.estimated_time) if unit.estimated_time else ''}。順番に進めても、必要な場所から始めてもかまいません。</p>{start_link}{special}{rating_count(unit.slug)}
  <details class="unit-meta"><summary>教材の状態とID</summary><p><span class="status-chip">{html.escape(unit.status)}</span> <code>{html.escape(unit.slug)}</code></p></details>
</section>
<section class="container resource-list primary-resources">
  <div><p class="eyebrow">LESSONS</p><h2>レッスン</h2><ol>{lessons or '<li class="resource-item-plain"><div>独立した本文ページはありません。</div></li>'}</ol></div>
</section>
<details class="container resource-list answer-resources"><summary>解答一覧を見る</summary><p>各レッスンを解き終えたあと、レッスン末の「答えを見る」から開けます。</p><ul>{answers or '<li class="resource-item-plain"><div>独立した解答ファイルはありません。</div></li>'}</ul></details>
<details class="container resource-list production-resources"><summary>案内・指導・制作資料を見る</summary><ul>{other or '<li class="resource-item-plain"><div>案内・制作資料はありません。</div></li>'}</ul></details>"""


def progress_counts(text: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for label in (
        "未着手",
        "調査済",
        "ドラフト",
        "QA済",
        "外部レビュー済",
        "人間レビュー済",
        "公開済",
    ):
        match = re.search(
            rf"^\|\s*(?:\*\*)?{re.escape(label)}(?:\*\*)?\s*\|\s*(?:\*\*)?(\d+)(?:\*\*)?",
            text,
            re.MULTILINE,
        )
        result[label] = int(match.group(1)) if match else 0
    return result


def progress_body(doc: Doc, rendered: str, units: dict[str, Unit]) -> str:
    counts = progress_counts(doc.path.read_text(encoding="utf-8"))
    cards = "".join(
        f'<div class="stat-card{" is-zero" if count == 0 else ""}"><span>{label}</span><strong>{count}</strong></div>'
        for label, count in counts.items()
    )
    source_h1 = doc.headings[0][2] if doc.headings and doc.headings[0][0] == 1 else "progress-title"
    row_count = rendered.count("data-search-item")
    included_count = len(units)
    included_statuses = Counter(unit.status for unit in units.values())
    included_human_reviewed = included_statuses.get("人間レビュー済", 0)
    included_external_reviewed = included_statuses.get("外部レビュー済", 0)
    registry_human_reviewed = counts.get("人間レビュー済", 0)
    registry_external_reviewed = counts.get("外部レビュー済", 0)
    human_query = urllib.parse.urlencode({"status": "人間レビュー済"})
    external_query = urllib.parse.urlencode({"status": "外部レビュー済"})
    canonical_progress_anchor = urllib.parse.quote("全単元一覧unit_id-順")
    return f"""
<header id="top" class="container unit-hero">
  <p class="eyebrow">制作状況 / 大人向け</p><h1 id="{html.escape(source_h1, quote=True)}">{html.escape(doc.title)}</h1>
  <p>レジストリから自動生成された、全単元と科目モジュールの現在地です。教材の同梱と、正式な人間レビュー済・公開済の状態は別です。</p>
</header>
<section class="container readable-now" aria-labelledby="readable-now-title"><div><p class="eyebrow">READ NOW</p><h2 id="readable-now-title">いま、このサイトで読める教材</h2><p><strong>{included_count}パッケージを掲載中。</strong>うち{included_human_reviewed}パッケージが人間レビュー済、{included_external_reviewed}パッケージが外部レビュー済です。</p></div><div class="readable-actions"><a class="button" href="{rel_href(Path('progress/index.html'), Path('browse/index.html'))}">掲載教材を見る</a><a href="?{human_query}#{canonical_progress_anchor}">人間レビュー済{registry_human_reviewed}件の進捗を見る</a><a href="?{external_query}#{canonical_progress_anchor}">外部レビュー済{registry_external_reviewed}件を見る</a></div></section>
<section class="container progress-summary" aria-labelledby="progress-summary-title"><h2 id="progress-summary-title">全体の状態別件数</h2><div class="stat-grid">{cards}</div></section>
<section class="container search-panel"><h2>表の行をしぼりこむ</h2><label for="progress-search">教科・学年・単元名・unit_id・状態</label><input id="progress-search" class="search-input" type="search" data-filter-input autocomplete="off" placeholder="例: 中3 平方根、外部レビュー済"><output class="filter-status" data-filter-status data-filter-unit="行" role="status" aria-live="polite">{row_count}行を表示</output></section>
<p class="container empty-state" data-empty-state hidden>一致する行がありません。検索語を短くして、もう一度ためしてください。</p>
<article class="container lesson-body progress-index">{rendered}</article>
"""


def about_body() -> str:
    commit = BUILD_CONTEXT["commit"]
    commit_short = commit[:8] if commit != "unknown" else "不明"
    commit_url = f"{REPO_URL}/tree/{commit}" if commit != "unknown" else REPO_URL
    source_ref = commit if commit != "unknown" else "main"
    notice_url = f"{REPO_URL}/blob/{source_ref}/NOTICE.md"
    disclaimer_url = f"{REPO_URL}/blob/{source_ref}/DISCLAIMER.md"
    methodology_url = f"{REPO_URL}/blob/{source_ref}/docs/METHODOLOGY.md"
    rating_notice = (
        '\n  <section><p class="eyebrow">09 / FEEDBACK</p><h2>評価ボタンで送るもの</h2>'
        '<p>レッスン末の評価ボタンは、1回押すとGoogle Apps Scriptへ単元ID、'
        'レッスン番号、3段階の評価を送ります。難しさの理由を選んだ場合は、'
        '同じ項目と選んだ理由のコードをもう1回送ります。'
        '名前、メールアドレス、自由記述、閲覧履歴は送りません。</p>'
        '<p>連打を減らすため、端末にはレッスンごとの押した日付だけを保存します。'
        'Cookieは使いません。単元の集計を読むときは単元IDだけをGoogleへ送ります。'
        '押さなくても、ページを開くたびに単元IDだけをGoogleへ送り、集計を読み込み、Googleの転送先（script.googleusercontent.com）を経て数を受け取ります。'
        '評価を送ったときも、Googleの転送先（script.googleusercontent.com）を経て応答が返ります。'
        'わかったの集計は10回を超えた場合だけ回数で表示します。'
        '同じ人を見分けないため、人数ではありません。</p>'
        '<p>受け口のスプレッドシートには受信時刻と送った項目が記録されます。'
        'Googleへの通信にはIPアドレスなどの通信情報が伴い、'
        'Google側のデータ取扱いにはGoogleの規約とプライバシーポリシーが適用されます。'
        '自由記述は評価の受け口に送らず、ひとこと書くリンクから既存のおたよりフォームを開けます。</p></section>'
        if SITE_CONFIG.get("rating_endpoint") else ""
    )
    return f"""
<section class="container unit-hero about-hero">
  <p class="eyebrow">ABOUT THIS EXHIBITION</p>
  <h1><span class="title-phrase">GitHubを知らなくても、</span><span class="title-phrase">ここで学べます。</span></h1>
  <p>このサイトは、GitHubに保存されたManabiGridの教材原稿を、読みやすい形へ自動変換した展示版です。教材を読むだけなら、GitHubのアカウントも操作も必要ありません。</p>
</section>
<article class="container about-body">
  <section><p class="eyebrow">01 / READ</p><h2>このサイトの仕事</h2><p>教科、単元、レッスンの順に開き、Markdownの記号を意識せずに教材を読むための場所です。登録、学習履歴の保存、アクセス解析はありません。検索語も端末の外へ送りません。</p><p><a class="button" href="../browse/index.html">教材をさがす</a></p></section>
  <section><p class="eyebrow">02 / REPOSITORY</p><h2>リポジトリページは、この順番で見る</h2><ol class="about-steps"><li><span class="about-step-text"><strong>まずREADMEを読む。</strong>プロジェクトの目的、いまある教材、注意点がまとまっています。</span></li><li><span class="about-step-text"><strong>フォルダ名を選んで、下へたどる。</strong>教材本文は<code>materials/</code>、進捗と単元一覧は<code>curriculum/</code>にあります。</span></li><li><span class="about-step-text"><strong>教材ファイルを開く。</strong><code>lesson_01.md</code>のようなMarkdownが原稿、<code>assets/</code>のSVGが図版です。</span></li></ol><p>{external(REPO_URL, 'GitHubでリポジトリを見る')}</p></section>
  <section><p class="eyebrow">03 / NO ACCOUNT</p><h2>アカウントがなくても、閲覧と保存ができる</h2><p>ページを見るだけならサインイン不要です。教材一式を保存したい場合は、リポジトリ上部の<strong>Code</strong>を開き、<strong>Download ZIP</strong>を選びます。ZIPはその時点のファイル一式で、自動更新はされません。</p></section>
  <section><p class="eyebrow">04 / ISSUE</p><h2>Issueで誤りを知らせる3ステップ</h2><ol class="about-steps"><li><span class="about-step-text">{external('https://github.com/signup', 'GitHubアカウントを作る')}か、持っているアカウントでサインインします。</span></li><li><span class="about-step-text">リポジトリの<strong>Issues</strong>を開き、<strong>New issue</strong>を選びます。</span></li><li><span class="about-step-text"><strong>誤り報告</strong>テンプレートを選び、対象ファイルと疑問点を書きます。</span></li></ol><p>{external('https://github.com/ManabiGrid/manabigrid/issues/new/choose', 'Issueテンプレートを選ぶ')} ／ {external(ISSUE_URL, '誤り報告を直接開く')}</p><p class="safety-note"><strong>大切:</strong> Issueはインターネット全体に公開されます。名前、学校名、住所、連絡先、顔写真などは書かないでください。アカウントを作りたくない場合は、{external(FORM_URL, 'おたよりフォーム')}を使えます。フォームはManabiGrid運営へ名前やメールアドレスを渡さず送れますが、Google Forms側のデータ取扱いにはGoogleの規約が適用されます。</p></section>
  <section><p class="eyebrow">05 / WORDS</p><h2>GitHub用語のミニ辞典</h2><dl class="github-glossary"><div><dt>リポジトリ</dt><dd>教材や図版、説明文をひとまとめに保管する場所。</dd></div><div><dt>コミット</dt><dd>「この時点の変更」を保存した記録。展示版は特定のコミットから作られます。</dd></div><div><dt>Issue</dt><dd>誤りや提案を、公開の話題として記録する場所。</dd></div><div><dt>Markdown</dt><dd>見出しや箇条書きを記号で表す、原稿向けのテキスト形式。</dd></div></dl></section>
  <section><p class="eyebrow">06 / SOURCE</p><h2>固定版で来歴を確かめる</h2><p>各レッスン末の「この教材の来歴」から、そのページを生成したMarkdownの固定版を確認できます。現在の展示は{external(commit_url, '正本コミット ' + commit_short)}から、{html.escape(BUILD_CONTEXT['generated_date'])}に生成しました。</p></section>
  <section><p class="eyebrow">07 / UPDATE</p><h2>正本が更新されたら、検査して展示を更新する</h2><p>この展示は正本の更新を定期的に確認し、変化があったときだけ再生成する設計です。リンク、本文、図版、来歴、公開検疫のすべてに通った生成物だけを次の展示候補にします。失敗時は直前の公開版を残します。</p><p><a class="text-link" href="../updates/index.html">この展示の更新履歴を見る</a></p></section>
  <section><p class="eyebrow">08 / RIGHTS</p><h2>制作方法と、再利用できる範囲</h2><p>教材本文の主要部分はAIが多段階で執筆し、別系統AIの批判レビューと人間の確認を組み合わせています。人間レビュー済への昇格状況は進捗一覧で区別しています。OpenAI、Anthropic、出典元の機関による公式・公認教材ではありません。</p><p>教材は原則CC BY 4.0ですが、出典を明記した引用、第三者資料、JP-COS LOD由来データ、名称・ロゴなどには別の条件があります。再利用前に{external(notice_url, '権利除外表')}、{external(disclaimer_url, '免責とAI生成の開示')}、{external(methodology_url, '制作方法')}を確認してください。</p></section>
{rating_notice}</article>"""


def search_index_entries(docs: list[Doc], units: dict[str, Unit]) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for doc in docs:
        if doc.kind not in {"lesson", "answer", "overview"}:
            continue
        entries.append(
            {
                "title": doc.title,
                "url": doc.output.as_posix(),
                "kind": kind_label(doc.kind),
                "subject": SUBJECTS[doc.subject][0] if doc.subject else "教材案内",
                "unit": units[doc.unit].title if doc.unit else "",
                "headings": [
                    {"title": title, "anchor": anchor}
                    for level, title, anchor in doc.headings
                    if level in {2, 3}
                ],
            }
        )
    return entries


def math_block_locations(docs: list[Doc]) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for doc in docs:
        lines = doc.path.read_text(encoding="utf-8").splitlines()
        for line_number, line in enumerate(lines, start=1):
            if line.strip().startswith("$$"):
                expression = line.strip().strip("$")[:160]
                is_prototype = (
                    doc.rel == MATHML_PROTOTYPE_SOURCE
                    and expression == MATHML_PROTOTYPE_EXPRESSION
                )
                found.append(
                    {
                        "source": doc.rel.as_posix(),
                        "line": line_number,
                        "expression": expression,
                        "rendering": (
                            "mathml-static-prototype"
                            if is_prototype
                            else "unicode-fallback"
                        ),
                    }
                )
    return found


def not_found_body() -> str:
    return f"""
<section class="container not-found" aria-labelledby="not-found-title">
  <p class="eyebrow">404 / LOST COORDINATE</p>
  <h1 id="not-found-title">この場所には、ページがありません。</h1>
  <p>URLが変わったか、入力した場所が少し違うようです。教材が消えたとは限りません。トップか教材一覧から、もう一度たどれます。</p>
  <div class="not-found-actions"><a class="button" href="{public_path_href(Path('index.html'))}">トップへ戻る</a><a href="{public_path_href(Path('browse/index.html'))}">教材をさがす</a></div>
</section>"""


def sitemap_xml(html_paths: Sequence[str]) -> str:
    urls = [
        public_url(Path(path))
        for path in html_paths
        if path != "404.html"
    ]
    body = "\n".join(
        f"  <url><loc>{html.escape(url)}</loc></url>" for url in urls
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + body
        + "\n</urlset>\n"
    )


def robots_text() -> str:
    base_path = urllib.parse.urlsplit(BUILD_CONTEXT["base_url"]).path.rstrip("/")
    allow_path = (base_path or "") + "/"
    return (
        "User-agent: *\n"
        f"Allow: {allow_path}\n"
        f"Sitemap: {urllib.parse.urljoin(BUILD_CONTEXT['base_url'], 'sitemap.xml')}\n"
    )


def clean(site_root: Path) -> None:
    for name in (
        "_assets",
        "_media",
        "about",
        "browse",
        "content",
        "curriculum",
        "progress",
        "subjects",
        "units",
        "updates",
    ):
        target = site_root / name
        if target.exists():
            if not target.is_dir():
                raise BuildError(f"生成先がディレクトリではありません: {target}")
            shutil.rmtree(target)
    for name in (
        ".nojekyll",
        "index.html",
        "404.html",
        "robots.txt",
        "sitemap.xml",
        "build-report.json",
        "check-report.json",
    ):
        target = site_root / name
        if target.exists():
            if not target.is_file():
                raise BuildError(f"生成先がファイルではありません: {target}")
            target.unlink()


def copy_assets(source: Path, site_root: Path) -> tuple[dict[Path, Path], int]:
    for name in ("site.css", "site.js", "theme.js", "favicon.svg"):
        if not (SITE_ROOT / "static" / name).exists():
            raise BuildError(f"static/{name} がありません")
    (site_root / "_assets").mkdir(parents=True)
    for name in ("site.css", "site.js", "theme.js", "favicon.svg"):
        shutil.copy2(SITE_ROOT / "static" / name, site_root / "_assets" / name)
    if SITE_CONFIG.get("rating_endpoint"):
        template = (SITE_ROOT / "static/rating.js").read_text(encoding="utf-8")
        marker = '"__RATING_ENDPOINT__"'
        if template.count(marker) != 1:
            raise BuildError("評価スクリプトの宛先テンプレートが不正です")
        (site_root / "_assets/rating.js").write_text(
            template.replace(marker, json.dumps(SITE_CONFIG["rating_endpoint"])),
            encoding="utf-8",
        )
        shutil.copy2(SITE_ROOT / "static/rating.css", site_root / "_assets/rating.css")
    og_source = source / OG_IMAGE_SOURCE
    if not og_source.is_file():
        raise BuildError(f"OG画像がありません: {OG_IMAGE_SOURCE}")
    if OG_IMAGE_OUTPUT.is_absolute() or ".." in OG_IMAGE_OUTPUT.parts:
        raise BuildError("og_image_output は出力先内の相対パスにしてください")
    og_target = site_root / OG_IMAGE_OUTPUT
    og_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(og_source, og_target)
    media: dict[Path, Path] = {}
    paths = sorted((source / "materials").rglob("*.svg"))
    for path in paths:
        validate_svg_source(path.read_text(encoding="utf-8"), path)
        output = Path("_media") / path.relative_to(source / "materials")
        target = site_root / output
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        media[path.resolve()] = output
    return media, len(paths)


def build(
    source: Path,
    site_root: Path,
    base_url: str = DEFAULT_BASE_URL,
    expected_source_sha: str | None = None,
) -> dict[str, object]:
    global MATH3_ORDER, SUBJECT_UNIT_ORDER
    source = source.resolve()
    site_root = site_root.resolve()
    if not (source / "materials").is_dir():
        raise BuildError(f"正本が見つかりません: {source}")
    if source == site_root or source in site_root.parents or site_root in source.parents:
        raise BuildError("正本と出力先は別ツリーにしてください")
    parsed_base = urllib.parse.urlsplit(base_url)
    if parsed_base.scheme != "https" or not parsed_base.netloc:
        raise BuildError("base URL は https の絶対URLにしてください")
    base_url = base_url.rstrip("/") + "/"
    site_commit = os.environ.get("MANABIGRID_SITE_COMMIT_SHA") or None
    if site_commit is not None and not re.fullmatch(r"[0-9a-f]{40}", site_commit):
        raise BuildError("MANABIGRID_SITE_COMMIT_SHAは小文字40桁で指定してください")
    before, source_origin, commit, source_verification = validate_source_checkout(
        source, expected_source_sha
    )
    commit_date = git(source, "show", "-s", "--format=%cI", "HEAD")
    generated_at = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    BUILD_CONTEXT.update(
        {
            "commit": commit,
            "commit_date": commit_date,
            "generated_at": generated_at,
            "generated_date": generated_at[:10],
            "base_url": base_url,
            "og_image_url": urllib.parse.urljoin(base_url, OG_IMAGE_OUTPUT.as_posix()),
        }
    )
    SUBJECT_UNIT_ORDER = subject_unit_orders_from_source(source)
    MATH3_ORDER = SUBJECT_UNIT_ORDER.get("jhs-math-3", [])
    curriculum_contract_version, allowed_statuses, curriculum_specs = (
        load_curriculum_contract()
    )
    updates, updates_truncated = collect_update_history(source)
    svg_guard_self_tests = self_test_svg_guard()
    validate_inline_math_source_registry(source)
    clean(site_root)
    media, svg_count = copy_assets(source, site_root)
    docs = collect_docs(source)
    register_new_subjects(source, docs)
    units = collect_units(source, docs)
    assign_answers(units)
    curriculum_units, curriculum_modules = parse_curriculum_progress(
        source, allowed_statuses
    )
    curriculum_families = collect_curriculum_families(
        source, units, curriculum_specs, curriculum_units
    )
    validate_material_curriculum_alignment(
        units, [*curriculum_units, *curriculum_modules]
    )
    stats = Stats(tagged_source=sum(d.tags for d in docs))
    resolver = Resolver(source, docs, media, units, stats)
    failures: list[dict[str, str]] = []
    document_title_counts = Counter(doc.title for doc in docs)

    for doc in docs:
        try:
            renderer = Markdown(doc, resolver, stats, doc.kind == "progress")
            rendered = renderer.render(doc.path.read_text(encoding="utf-8"))
            if doc.unit == "jhs-math-3-diagnostic":
                rendered = link_diagnostic_unit_mentions(rendered, doc.output, units)
            body = progress_body(doc, rendered, units) if doc.kind == "progress" else doc_body(doc, rendered, units)
            metadata_title = doc.title
            if document_title_counts[doc.title] > 1 and doc.unit in units:
                metadata_title = f"{doc.title}｜{units[doc.unit].title}"
            metadata_description = f"ManabiGrid {kind_label(doc.kind)}: {metadata_title}"
            write(
                site_root / doc.output,
                page(
                    doc.output,
                    metadata_title,
                    metadata_description,
                    body,
                    doc_crumbs(doc, units),
                    f"page-{doc.kind}",
                    doc,
                ),
            )
        except Exception as exc:
            failures.append({"source": doc.rel.as_posix(), "error": str(exc)})
    if failures:
        raise BuildError("; ".join(f"{f['source']}: {f['error']}" for f in failures[:8]))

    write(
        site_root / "index.html",
        page(
            Path("index.html"),
            "つまずいたところから学び直せる教材",
            "ManabiGridの教材を読みやすく並べた静的展示サイト",
            home_body(
                units,
                updates,
                curriculum_families,
            ),
            [("トップ", None)],
            "page-home",
        ),
    )
    write(
        site_root / "browse/index.html",
        page(
            Path("browse/index.html"),
            "教材をさがす",
            "教科、単元、レッスンの順に教材を探せます",
            browse_body(units),
            [("トップ", Path("index.html")), ("教材をさがす", None)],
            "page-browse",
        ),
    )
    write(
        site_root / "about/index.html",
        page(
            Path("about/index.html"),
            "このサイトとGitHubの関係",
            "ManabiGrid展示版の読み方、正本GitHub、更新と誤り報告の案内",
            about_body(),
            [("トップ", Path("index.html")), ("このサイトについて", None)],
            "page-about",
        ),
    )
    write(
        site_root / "curriculum/index.html",
        page(
            Path("curriculum/index.html"),
            "中学・高校の学習グリッド",
            "ManabiGridの中学・高校5教科と準備中教材を含む全体図",
            curriculum_index_body(
                curriculum_families, curriculum_modules
            ),
            [("トップ", Path("index.html")), ("学習グリッド", None)],
            "page-curriculum-index",
        ),
    )
    for family in curriculum_families:
        output = Path("curriculum") / family.spec.slug / "index.html"
        write(
            site_root / output,
            page(
                output,
                f"{family.spec.label}の学習グリッド",
                f"ManabiGrid {family.spec.label}の単元全体図と教材掲載状況",
                curriculum_family_body(family, units, allowed_statuses),
                [
                    ("トップ", Path("index.html")),
                    ("学習グリッド", Path("curriculum/index.html")),
                    (family.spec.label, None),
                ],
                "page-curriculum-family",
            ),
        )
    write(
        site_root / "curriculum/modules/index.html",
        page(
            Path("curriculum/modules/index.html"),
            "診断・巻末資料など",
            "ManabiGridの科目モジュール、診断、巻末資料の登録状況",
            curriculum_modules_body(
                curriculum_modules, units, allowed_statuses
            ),
            [
                ("トップ", Path("index.html")),
                ("学習グリッド", Path("curriculum/index.html")),
                ("診断・巻末資料など", None),
            ],
            "page-curriculum-modules",
        ),
    )
    write(
        site_root / "updates/index.html",
        page(
            Path("updates/index.html"),
            "更新履歴",
            "ManabiGrid展示版に関わる正本GitHubの更新履歴",
            updates_body(updates),
            [("トップ", Path("index.html")), ("更新履歴", None)],
            "page-updates",
        ),
    )
    write(
        site_root / "404.html",
        page(
            Path("404.html"),
            "ページが見つかりません",
            "ManabiGrid展示版でページを見つけられなかったときの案内",
            not_found_body(),
            [("ページが見つかりません", None)],
            "page-not-found",
            robots="noindex, follow",
            canonical=False,
            base_path_links=True,
        ),
    )
    for subject in sorted(SUBJECTS, key=lambda s: SUBJECTS[s][1]):
        output = Path("subjects") / subject / "index.html"
        write(
            site_root / output,
            page(
                output,
                f"{SUBJECTS[subject][0]}の教材一覧",
                f"ManabiGrid {SUBJECTS[subject][0]}の教材一覧",
                subject_body(subject, subject_units(units, subject), docs),
                [
                    ("トップ", Path("index.html")),
                    ("教材をさがす", Path("browse/index.html")),
                    (SUBJECTS[subject][0], None),
                ],
                "page-subject",
            ),
        )
    for unit in sorted(units.values(), key=lambda u: (SUBJECTS[u.subject][1], unit_sort(u))):
        output = Path("units") / unit.slug / "index.html"
        write(
            site_root / output,
            page(
                output,
                unit.title,
                f"ManabiGrid {unit.title}のレッスン・解答一覧",
                unit_body(unit),
                [
                    ("トップ", Path("index.html")),
                    ("教材をさがす", Path("browse/index.html")),
                    (SUBJECTS[unit.subject][0], Path("subjects") / unit.subject / "index.html"),
                    (unit.title, None),
                ],
                "page-unit",
            ),
        )

    search_entries = search_index_entries(docs, units)
    search_json = json.dumps(search_entries, ensure_ascii=False, indent=2) + "\n"
    write(site_root / "_assets/search-index.json", search_json)
    write(
        site_root / "_assets/search-index.js",
        "window.MANABIGRID_SEARCH_INDEX = "
        + json.dumps(search_entries, ensure_ascii=False, separators=(",", ":"))
        + ";\n",
    )

    write(site_root / ".nojekyll", "")
    html_paths = sorted(
        path.relative_to(site_root).as_posix()
        for path in iter_public_files(site_root)
        if path.suffix.lower() == ".html"
    )
    write(site_root / "robots.txt", robots_text())
    write(site_root / "sitemap.xml", sitemap_xml(html_paths))

    after = git(source, "status", "--porcelain", "--untracked-files=all")
    if after != before:
        raise BuildError("ビルド前後で正本Git状態が変わりました")
    source_files = [
        {
            "source": d.rel.as_posix(),
            "output": d.output.as_posix(),
            "sha256": d.sha256,
            "kind": d.kind,
            "answer_target": d.answer_target.as_posix() if d.answer_target else None,
            "frontmatter_stripped": d.frontmatter,
        }
        for d in docs
    ]
    report: dict[str, object] = {
        "status": "built",
        "generated_at": generated_at,
        "source": {
            "repository": REPO_URL,
            "origin": source_origin,
            "commit": commit,
            "verified_against": source_verification,
            "commit_date": commit_date,
            "git_status_before": before,
            "git_status_after": after,
        },
        "markdown": {
            "expected": len(docs),
            "converted": len(docs),
            "failed": failures,
            "success_rate_percent": 100.0,
        },
        "pages": {
            "total": len(html_paths),
            "content": len(docs),
            "top": 1,
            "browse": 1,
            "about": 1,
            "updates": 1,
            "not_found": 1,
            "curriculum": len(curriculum_families) + 2,
            "subjects": len(SUBJECTS),
            "units": len(units),
        },
        "curriculum_grid": {
            "source": "curriculum_progress_index_and_canonical_materials",
            "contract_version": curriculum_contract_version,
            "progress_index_sha256": sha(source / "curriculum/PROGRESS_INDEX.md"),
            "families": [
                {
                    "slug": family.spec.slug,
                    "label": family.spec.label,
                    "school": family.spec.school,
                    "subject": family.spec.subject,
                    "href": f"curriculum/{family.spec.slug}/index.html",
                    "registered_units": len(family.items),
                    "status_counts": {
                        status: family.status_counts[status]
                        for status in allowed_statuses
                        if family.status_counts[status]
                    },
                    "material_subjects": family.material_subjects,
                    "packages": family.package_count,
                    "lesson_pages": family.lesson_page_count,
                    "availability": family.availability,
                }
                for family in curriculum_families
            ],
            "total_entries": len(curriculum_families),
            "available_entries": sum(
                family.availability == "available" for family in curriculum_families
            ),
            "preparing_entries": sum(
                family.availability == "preparing" for family in curriculum_families
            ),
            "registered_units": len(curriculum_units),
            "registered_modules": len(curriculum_modules),
            "total_packages": len(units),
            "total_lesson_pages": sum(len(unit.lessons) for unit in units.values()),
        },
        "features": {
            "frontmatter_stripped": sum(d.frontmatter for d in docs),
            "tagged_blocks_source": stats.tagged_source,
            "tagged_blocks_rendered": stats.tagged_rendered,
            "svg_references": stats.svg_references,
            "inline_svg_rendered": stats.svg_inlined,
            "svg_source": svg_count,
            "svg_copied": len(media),
            "svg_guard_self_tests": svg_guard_self_tests,
            "review_state_conflicts": [
                {
                    "source": doc.rel.as_posix(),
                    "registry_status": units[doc.unit].status,
                }
                for doc in docs
                if doc.unit
                and has_review_state_conflict(
                    doc.path.read_text(encoding="utf-8"), units[doc.unit].status
                )
            ],
            "repaired_source_links": stats.repaired_links,
            "search_index_entries": len(search_entries),
            "update_history_entries": len(updates),
            "mathml_static_prototypes": stats.mathml_prototypes,
            "inline_math_trials": [
                {
                    "id": trial.trial_id,
                    "source": trial.source.as_posix(),
                    "output": output_for(trial.source).as_posix(),
                    "expression": trial.literal,
                    "aria_label": trial.aria_label,
                    "expected_occurrences": trial.expected_occurrences,
                    "rendered_occurrences": stats.inline_math_rendered[
                        trial.trial_id
                    ],
                }
                for trial in INLINE_MATH_TRIALS
            ],
            "inline_math_rendered": sum(stats.inline_math_rendered.values()),
            "og_image": {
                "source": OG_IMAGE_SOURCE.as_posix(),
                "output": OG_IMAGE_OUTPUT.as_posix(),
                "sha256": sha(site_root / OG_IMAGE_OUTPUT),
            },
            "sitemap_entries": len([path for path in html_paths if path != "404.html"]),
            "progress_disclosures": sum(
                (site_root / path).read_text(encoding="utf-8").count(
                    'class="progress-table-disclosure"'
                )
                for path in html_paths
                if path == "progress/index.html"
            ),
            "display_math_locations": math_block_locations(docs),
        },
        "math3_route": {
            "source": "materials/jhs-math-3/README.md",
            "order": MATH3_ORDER,
            "learning_unit_count": len(
                [
                    slug
                    for slug in MATH3_ORDER
                    if slug in units
                    and slug not in {"jhs-math-3-diagnostic", "jhs-math-3-appendix"}
                ]
            ),
            "units": [
                {
                    "slug": slug,
                    "title": units[slug].title,
                    "lessons": len(units[slug].lessons),
                    "estimated_time": units[slug].estimated_time,
                }
                for slug in MATH3_ORDER
                if slug in units
            ],
        },
        "update_history": {
            "source": "canonical_git_history",
            "order": "first_parent",
            "limit": 50,
            "source_checkout_complete": True,
            "scope": "public_display_sources",
            "truncated": updates_truncated,
            "entries": [
                {
                    "commit": entry.commit,
                    "date": entry.date,
                    "title": entry.title,
                    "categories": list(entry.categories),
                    "public_files": len(entry.paths),
                }
                for entry in updates
            ],
        },
        "publication": {
            "site_repository": SITE_CONFIG["site_repository"],
            "base_url": base_url,
            "deployment_artifact_allowlist": "public_site.py",
            "site_commit": site_commit,
        },
        "source_files": source_files,
    }
    write(site_root / "build-report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=SITE_ROOT)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument(
        "--expected-source-sha",
        help="workflow等が独立取得した正本mainの小文字40桁SHA",
    )
    parser.add_argument("--no-check", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = build(
            args.source,
            args.output,
            args.base_url,
            args.expected_source_sha,
        )
        print(
            f"生成完了: Markdown {report['markdown']['converted']}/"
            f"{report['markdown']['expected']}件、HTML {report['pages']['total']}ページ"
        )
        if not args.no_check:
            subprocess.run(
                [
                    sys.executable,
                    str(args.output.resolve() / "check_site.py"),
                    str(args.output.resolve()),
                    "--source",
                    str(args.source.resolve()),
                    *(
                        ["--expected-source-sha", args.expected_source_sha]
                        if args.expected_source_sha
                        else []
                    ),
                ],
                check=True,
            )
        return 0
    except (BuildError, OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

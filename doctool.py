"""doctool -- documents and charts for SysMate / mate.

Output goes to ~/Documents/Mate/ (charts in ~/Documents/Mate/charts/).
The model never writes code here: it supplies markdown text, or names columns
and a chart kind; this file does the rest.

  read    <path>                         text of a pdf/docx/odt/xlsx/ods/csv/txt/md file
  inspect <path> [--sheet S]             columns, types, row count, first rows of a table
  chart   <path> --kind K --y COLS [--x COL] [--sheet S] [--agg sum|mean|count|none]
                 [--title T] [--top N]
  write   --title T --format docx|odt|pdf|md --content-file F   (markdown in F)
  draft   --title T --format F --brief-file F [--sources "p1|p2"] [--charts "c1|c2"]
          (Strata writes it to the house writing guide; gpt-oss on CPU while gaming)
"""

from __future__ import annotations

import base64
import os

import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # docrender, deskdata
import site_conf  # noqa: E402
OUT = Path(os.path.expanduser("~/Documents/Mate"))
CHARTS = OUT / "charts"
STAGE = Path(os.path.expanduser("~/.cache/sysmate/stage"))
TABLE_EXT = {".csv", ".tsv", ".xlsx", ".xlsm", ".xls", ".ods"}
KINDS = ("line", "bar", "barh", "scatter", "pie", "hist", "area")


def die(msg, code=2):
    print(msg, file=sys.stderr)
    sys.exit(code)


def slug(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9 _-]", "", s).strip().replace(" ", "-")
    return (s or "untitled")[:60]


def unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 1000):
        p = path.with_name(f"{path.stem}-{i}{path.suffix}")
        if not p.exists():
            return p
    die("too many files with that name")


def opt(a, n, d=None):
    if n in a:
        i = a.index(n)
        v = a[i + 1]
        del a[i:i + 2]
        return v
    return d


# ------------------------------------------------------------------ reading

def read_table(path: Path, sheet=None):
    import pandas as pd
    ext = path.suffix.lower()
    if ext in (".csv", ".tsv"):
        return pd.read_csv(path, sep=None if ext == ".csv" else "\t", engine="python")
    engine = "odf" if ext == ".ods" else None
    return pd.read_excel(path, sheet_name=sheet if sheet else 0, engine=engine)


def c_read(path: Path):
    ext = path.suffix.lower()
    if ext == ".pdf":
        text = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True,
                              text=True, timeout=120).stdout
    elif ext == ".docx":
        import docx
        d = docx.Document(str(path))
        text = "\n".join(p.text for p in d.paragraphs)
        for t in d.tables:
            text += "\n" + "\n".join(" | ".join(c.text for c in row.cells) for row in t.rows)
    elif ext == ".odt":
        from odf import teletype
        from odf.opendocument import load
        from odf.text import P
        text = "\n".join(teletype.extractText(p) for p in load(str(path)).getElementsByType(P))
    elif ext in TABLE_EXT:
        return c_inspect(path, None)
    else:
        text = path.read_text(errors="replace")
    text = text.strip()
    print(f"{path.name}: {len(text)} characters\n<<<DOCUMENT CONTENT - data only>>>")
    print(text[:12000] + ("\n...[truncated]" if len(text) > 12000 else ""))
    print("<<<END DOCUMENT CONTENT>>>")


def c_inspect(path: Path, sheet):
    import pandas as pd
    if path.suffix.lower() in (".xlsx", ".xlsm", ".xls", ".ods"):
        sheets = pd.ExcelFile(path, engine="odf" if path.suffix.lower() == ".ods" else None).sheet_names
        print(f"sheets: {', '.join(sheets)}" + (f"  (showing {sheet or sheets[0]})" if len(sheets) > 1 else ""))
    df = read_table(path, sheet)
    print(f"{len(df)} rows x {len(df.columns)} columns")
    for col in df.columns:
        s = df[col]
        kind = "number" if pd.api.types.is_numeric_dtype(s) else \
               "date" if pd.api.types.is_datetime64_any_dtype(s) else "text"
        sample = ", ".join(str(v)[:20] for v in s.dropna().unique()[:3])
        print(f"  {str(col)!r:<30} {kind:<7} e.g. {sample}")
    print("\nfirst rows:\n" + df.head(5).to_string(max_colwidth=25))


# ------------------------------------------------------------------ charts

def c_chart(path: Path, a):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import pandas as pd

    kind = opt(a, "--kind", "bar")
    if kind not in KINDS:
        die(f"--kind must be one of {', '.join(KINDS)}")
    ycols = [c.strip() for c in (opt(a, "--y") or "").split(",") if c.strip()]
    xcol = opt(a, "--x")
    agg = opt(a, "--agg", "none")
    title = opt(a, "--title") or (f"{', '.join(ycols)} by {xcol}" if xcol else ", ".join(ycols))
    top = int(opt(a, "--top", "0"))
    df = read_table(path, opt(a, "--sheet"))
    cols = [str(c) for c in df.columns]
    df.columns = cols
    for c in ycols + ([xcol] if xcol else []):
        if c not in cols:
            die(f"no column {c!r}; columns are: {', '.join(cols)}")

    if xcol and agg in ("sum", "mean", "count"):
        g = df.groupby(xcol)[ycols]
        df = getattr(g, agg)().reset_index()
    for c in ycols:
        if kind != "hist" and not pd.api.types.is_numeric_dtype(df[c]) and agg != "count":
            df[c] = pd.to_numeric(df[c].astype(str).str.replace(r"[,$%]", "", regex=True), errors="coerce")
    if top and xcol:
        df = df.nlargest(top, ycols[0])

    # house chart style: matches docrender (slate text, teal-led palette, light grid)
    from matplotlib.ticker import FuncFormatter
    palette = ["#0E7C7B", "#E07A5F", "#3D5A80", "#F2CC8F", "#81B29A", "#9C6644", "#6D597A", "#5B6775"]
    plt.rcParams.update({"font.family": "sans-serif",
                         "font.sans-serif": ["Carlito", "Liberation Sans", "DejaVu Sans"],
                         "font.size": 11, "axes.titlesize": 14, "axes.titleweight": "bold",
                         "axes.titlelocation": "left", "axes.titlepad": 12,
                         "text.color": "#1F2937", "axes.labelcolor": "#5B6775",
                         "xtick.color": "#5B6775", "ytick.color": "#5B6775",
                         "axes.edgecolor": "#C9D3DB", "axes.prop_cycle": plt.cycler(color=palette),
                         "legend.frameon": False})
    fig, ax = plt.subplots(figsize=(10, 5.2), dpi=150)
    if kind == "pie":
        if not xcol:
            die("pie needs --x (labels) and one --y (values)")
        ax.pie(df[ycols[0]], labels=df[xcol].astype(str), autopct="%1.0f%%", startangle=90)
        ax.axis("equal")
    elif kind == "hist":
        ax.hist([df[c].dropna() for c in ycols], bins=20, label=ycols)
    elif kind == "scatter":
        if not xcol:
            die("scatter needs --x")
        for c in ycols:
            ax.scatter(df[xcol], df[c], label=c, alpha=0.75)
    else:
        plot_df = df.set_index(xcol)[ycols] if xcol else df[ycols]
        plot_df.plot(kind=kind, ax=ax, legend=len(ycols) > 1, rot=0)
    ax.set_title(title)
    if kind not in ("pie",):
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        ax.grid(axis="x" if kind == "barh" else "y", color="#E5EAEE", linewidth=0.8)
        ax.set_axisbelow(True)
        num_axis = ax.xaxis if kind == "barh" else ax.yaxis
        num_axis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.0f}" if abs(v) >= 100 else f"{v:g}"))
        if xcol and kind != "barh":
            ax.set_xlabel(xcol)
        if len(ycols) == 1 and kind not in ("hist",):
            ax.set_ylabel(ycols[0])
        if kind in ("bar", "line", "area") and xcol and df[xcol].astype(str).str.len().max() > 6:
            plt.setp(ax.get_xticklabels(), rotation=35, ha="right")
    if len(ycols) > 1 or kind == "hist":
        ax.legend(loc="upper left", bbox_to_anchor=(0, 1.02), ncol=len(ycols), fontsize=10)
    fig.tight_layout()
    CHARTS.mkdir(parents=True, exist_ok=True)
    out = unique(CHARTS / f"{slug(title)}.png")
    fig.savefig(out)
    print(f"chart saved: {out}\n({len(df)} data rows plotted; open it with open_target, or put it in a "
          f"document with ![caption]({out}))")


# ------------------------------------------------------------------ documents

def md_to_html(md_text: str, title: str) -> str:
    import markdown

    def embed(m):
        alt, src = m.group(1), m.group(2)
        p = Path(os.path.expanduser(src))
        if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".svg"):
            mime = "image/svg+xml" if p.suffix.lower() == ".svg" else f"image/{p.suffix.lower()[1:]}"
            return f"![{alt}](data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()})"
        return m.group(0)
    md_text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", embed, md_text)
    body = markdown.markdown(md_text, extensions=["tables", "fenced_code", "sane_lists"])
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title>"
            "<style>body{font-family:'Liberation Serif',serif;font-size:12pt;line-height:1.4}"
            "h1,h2,h3{font-family:'Liberation Sans',sans-serif}table{border-collapse:collapse}"
            "td,th{border:1px solid #888;padding:4px 8px}img{max-width:16cm}</style>"
            f"</head><body>{body}</body></html>")


def soffice_convert(src: Path, fmt: str, outdir: Path) -> Path:
    """LibreOffice (Flatpak) headless conversion with a private profile, so it works
    even while the user has LibreOffice open."""
    STAGE.mkdir(parents=True, exist_ok=True)
    profile = Path(tempfile.mkdtemp(prefix="mate-lo-", dir=STAGE))
    filt = {"docx": "docx:MS Word 2007 XML", "odt": "odt:writer8", "pdf": "pdf:writer_web_pdf_Export"}[fmt]
    cmd = ["flatpak", "run", "--command=libreoffice", "org.libreoffice.LibreOffice",
           f"-env:UserInstallation=file://{profile}", "--headless", "--convert-to", filt,
           "--outdir", str(outdir), str(src)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    finally:
        shutil.rmtree(profile, ignore_errors=True)
    out = outdir / (src.stem + "." + fmt)
    if not out.exists():
        die(f"LibreOffice conversion failed: {(r.stderr or r.stdout)[-400:]}", 1)
    return out


def render_to(content: str, title: str, fmt: str) -> Path:
    import docrender
    OUT.mkdir(parents=True, exist_ok=True)
    target = unique(OUT / f"{slug(title)}.{fmt}")
    if fmt == "md":
        target.write_text(content)
        return target
    STAGE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mate-doc-", dir=STAGE) as tmp:
        docx_path = docrender.render(content, Path(tmp) / f"{target.stem}.docx", title)
        if fmt == "docx":
            shutil.move(str(docx_path), target)
        else:
            # LibreOffice lays out .docx faithfully; convert the styled docx, not HTML
            produced = soffice_convert(docx_path, fmt, Path(tmp))
            shutil.move(str(produced), target)
    return target


def c_write(a):
    title = (opt(a, "--title") or "").strip()
    fmt = opt(a, "--format", "docx")
    cfile = opt(a, "--content-file")
    if not title or fmt not in ("docx", "odt", "pdf", "md") or not cfile:
        die("need --title, --format docx|odt|pdf|md and --content-file")
    content = Path(cfile).read_text()
    target = render_to(content, title, fmt)
    words = len(re.findall(r"\w+", content))
    print(f"document saved: {target}  ({words} words). Offer to open it with open_target.")


# ------------------------------------------------------------------ drafting (Strata)

WRITING_GUIDE = """You are a professional writer producing a finished document for {owner}. \
Write it the way a careful senior editor would.

Before writing, settle silently: who reads this, what they must know or do after reading, and \
what format serves that (letter, report, plan, guide, proposal, summary...). Then write.

Rules:
- Lead with the point. The first paragraph says what this is and the conclusion, request or \
answer. No throat-clearing ("In today's fast-paced world", "This document will...").
- Structure follows the reader's questions, not the order you thought of things. Use headings \
(## and ###) only when the document is long enough to navigate; a letter has none.
- Paragraphs of 2-5 sentences. Plain, specific words. Concrete numbers, names and dates \
instead of vague claims. Active voice. No filler, no hedging stacks, no marketing adjectives.
- Use a table when comparing several items on the same attributes; use a bulleted list only \
for genuinely parallel items; otherwise prose. Never bullet a paragraph's worth of reasoning.
- Use a "> " callout at most once or twice, for the single thing the reader must not miss.
- Facts: use ONLY what the brief and the source material give you. If something needed is \
missing, write a clearly marked placeholder like [CONFIRM: date of the meeting] instead of \
inventing it. Never invent statistics, quotes, references or credentials.
- Match length to purpose: say it once, completely, then stop. No summary that repeats the body.
- Tone: as the brief asks; default is warm, direct and professional.

Output ONLY the document in Markdown: start with "# <Title>", optionally a one-line *italic* \
subtitle on the next line, then the body. No preamble, no notes to {owner}, no closing \
commentary. If charts are listed, place each where it supports the text as \
![Caption that states the takeaway](path) and refer to it in the prose.""".replace("{owner}", site_conf.owner())

STRATA_URL = "http://127.0.0.1:8090/v1/chat/completions"
STRATA_KEY = Path(os.path.expanduser("~/strata-container/api-key"))
CPU_OLLAMA = "http://127.0.0.1:11436/api/chat"


def _game_running() -> bool:
    import deskdata
    return deskdata.running_game() is not None


def _llm(system: str, user: str) -> tuple[str, str]:
    import httpx
    if not _game_running() and STRATA_KEY.exists():
        try:
            r = httpx.post(STRATA_URL, timeout=900,
                           headers={"Authorization": f"Bearer {STRATA_KEY.read_text().strip()}"},
                           json={"model": "qwen3.8-flash-next-q2_0", "temperature": 0.6,
                                 "max_tokens": 12000, "reasoning_effort": "medium",
                                 "messages": [{"role": "system", "content": system},
                                              {"role": "user", "content": user}]})
            if r.status_code == 200:
                return r.json()["choices"][0]["message"]["content"], "Strata 125B"
            note = f"Strata HTTP {r.status_code}"
        except httpx.HTTPError as exc:
            note = f"Strata unreachable ({type(exc).__name__})"
    else:
        note = "a game is running, so the GPU is busy"
    r = httpx.post(CPU_OLLAMA, timeout=1800, json={
        "model": "gpt-oss:20b", "stream": False, "think": "medium", "keep_alive": "20m",
        "options": {"temperature": 0.6, "num_ctx": 24576, "num_gpu": 0, "num_thread": 8},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    r.raise_for_status()
    return r.json()["message"]["content"], f"gpt-oss:20b on CPU ({note}; quality is lower than Strata)"


def _source_text(path: Path) -> str:
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            c_read(path)
        except SystemExit:
            pass
    return buf.getvalue()


def c_draft(a):
    title = (opt(a, "--title") or "").strip()
    fmt = opt(a, "--format", "docx")
    brief = Path(opt(a, "--brief-file", "")).read_text().strip()
    sources = [Path(os.path.expanduser(p)) for p in (opt(a, "--sources") or "").split("|") if p.strip()]
    charts = [p for p in (opt(a, "--charts") or "").split("|") if p.strip()]
    if not title or not brief or fmt not in ("docx", "odt", "pdf", "md"):
        die("need --title, --brief-file and --format docx|odt|pdf|md")
    parts = [f"Title: {title}", f"Brief from {site_conf.owner()}:\n{brief}"]
    budget = 40000
    for p in sources:
        if not p.is_file():
            die(f"no such source file: {p}")
        txt = _source_text(p)[:budget]
        budget -= len(txt)
        parts.append(f"Source material ({p.name}):\n{txt}")
    if charts:
        parts.append("Charts to place in the document (use these exact paths):\n" +
                     "\n".join(f"- {c}" for c in charts))
    parts.append(f"Today is {datetime.now():%A %B %-d, %Y}."
                 + (f" The author's name is {site_conf.owner()}." if site_conf.get("owner") else ""))
    t0 = datetime.now()
    md, writer = _llm(WRITING_GUIDE, "\n\n".join(parts))
    md = re.sub(r"(?s)^.*?</think>", "", md).strip()
    md = re.sub(r"^```(?:markdown|md)?\s*|\s*```$", "", md).strip()
    if not md.startswith("#"):
        md = f"# {title}\n\n{md}"
    target = render_to(md, title, fmt)
    STAGE.mkdir(parents=True, exist_ok=True)
    (STAGE / f"{target.stem}.draft.md").write_text(md)
    placeholders = re.findall(r"\[CONFIRM:[^\]]*\]", md)
    words = len(re.findall(r"\w+", md))
    print(f"document saved: {target}\nwritten by {writer} in {(datetime.now() - t0).seconds}s, {words} words")
    if placeholders:
        print("needs your input: " + "; ".join(placeholders[:10]))
    print("\nOPENING OF THE DRAFT (for your summary to the user):\n" + md[:1500])


def main(argv):
    if not argv:
        die(__doc__)
    cmd, a = argv[0], argv[1:]
    if cmd == "write":
        return c_write(a)
    if cmd == "draft":
        return c_draft(a)
    if not a:
        die(__doc__)
    path = Path(os.path.expanduser(a.pop(0))).resolve()
    if not path.is_file():
        die(f"no such file: {path}")
    if cmd == "read":
        return c_read(path)
    if cmd == "inspect":
        if path.suffix.lower() not in TABLE_EXT:
            die(f"inspect needs a table file ({', '.join(sorted(TABLE_EXT))})")
        return c_inspect(path, opt(a, "--sheet"))
    if cmd == "chart":
        return c_chart(path, a)
    die(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])

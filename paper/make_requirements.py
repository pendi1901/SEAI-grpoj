"""Write paper/requirements.tex from docs/requirements/*.md (the asks verbatim)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMES = {"process": "software process (pom3a); client: the head of delivery",
         "health": "project health (Health-ClosedIssues0000); client: the forecasting analyst",
         "hr": "HR attrition (IBM); client: the head of people"}


def esc(s):
    s = s.replace("\\", r"\textbackslash{}")
    for a, b in [("&", r"\&"), ("%", r"\%"), ("$", r"\$"), ("#", r"\#"), ("_", r"\_")]:
        s = s.replace(a, b)
    s = re.sub(r'"([^"]*)"', r"``\1''", s)
    return s.replace("\u2019", "'").replace("\u201c", "``").replace("\u201d", "''")


out = []
for dom in ["process", "health", "hr"]:
    rows = []
    for line in open(ROOT / "docs" / "requirements" / f"{dom}.md", encoding="utf8"):
        m = re.match(r"^\|\s*(\d+)\s*\|\s*(.*?)\s*\|\s*(\w+)\s*\|\s*$", line)
        if m and 1 <= int(m.group(1)) <= 20:
            rows.append((m.group(1), esc(m.group(2)), m.group(3)))
    assert len(rows) == 20, (dom, len(rows))
    out.append("\\begin{table}[tbp]\n"
               f"\\caption{{The twenty asks, {NAMES[dom]}. Asks 11--20 follow up on asks 1--10.}}\n"
               f"\\label{{tab:req-{dom}}}\n\\footnotesize\n"
               "\\begin{tabularx}{\\textwidth}{@{}rXl@{}}\n\\toprule\n"
               "\\# & the client asks & skill\\\\\n\\midrule\n")
    for n, ask, skill in rows:
        out.append(f"{n} & {ask} & {skill}\\\\\n")
        if n == "10":
            out.append("\\midrule\n")
    out.append("\\bottomrule\n\\end{tabularx}\n\\end{table}\n\n")
(ROOT / "paper" / "requirements.tex").write_text("".join(out), "utf8")
print("wrote paper/requirements.tex")

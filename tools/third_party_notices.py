"""Third-party licences: what MagnifyData bundles, installs and pulls -- and a check that the list is complete.

The open-source release writes NOTICE and THIRD_PARTY_NOTICES.md from this module and refuses to
build when check() finds a problem:

  * a folder of vendored code under ui/static that is not listed in VENDORED, or a listed licence file that is missing;
  * a Python requirement whose licence cannot be told from its installed package;
  * a requirement under a strong-copyleft or non-free licence (GPL without "Lesser", AGPL, SSPL, proprietary).

LGPL / MPL libraries used as libraries are allowed and named as such.

    python tools/third_party_notices.py            # print the notices for this tree
    python tools/third_party_notices.py --check    # list problems; exit 1 if any
"""
import os
import re
import sys

# Code shipped inside the source tree. Add an entry when a new library is vendored -- the check refuses otherwise.
VENDORED = [
    {
        "path": "ui/static/monaco",
        "name": "Monaco Editor",
        "version": "0.52.2",
        "licence": "MIT",
        "copyright": "Copyright (c) 2016 - present Microsoft Corporation",
        "url": "https://github.com/microsoft/monaco-editor",
        "licence_file": "ui/static/monaco/LICENSE.txt",
        "notices_file": "ui/static/monaco/ThirdPartyNotices.txt",
        "note": "the minified runtime, trimmed to the SQL editor (see ui/static/monaco/LICENSE.md)",
    },
]

# What building or running the Docker setup fetches -- not part of the source tree, but the user receives or accepts it.
IMAGE_PARTS = [
    {
        "name": "Microsoft ODBC Driver 18 for SQL Server (msodbcsql18)",
        "marker": ("Dockerfile", "msodbcsql18"),
        "terms": "Microsoft's own licence terms (not an open-source licence). The Dockerfile installs it with "
                 "ACCEPT_EULA=Y, which accepts those terms on behalf of whoever builds the image. It is needed only to "
                 "reach SQL Server, Azure SQL or Microsoft Fabric. Read Microsoft's licence terms for the driver "
                 "before building; to build without it, remove the msodbcsql18 lines from the Dockerfile.",
    },
    {"name": "python:3.11-slim-bookworm (the base image)", "marker": ("Dockerfile", "python:3.11-slim-bookworm"),
     "terms": "Python (PSF licence) on Debian 12 -- each Debian package under its own licence."},
    {"name": "pgvector/pgvector (the database container)", "marker": ("docker-compose*.yml", "pgvector/pgvector"),
     "terms": "PostgreSQL (PostgreSQL Licence) with the pgvector extension (PostgreSQL Licence)."},
    {"name": "ollama/ollama (optional, local AI models)", "marker": ("docker-compose*.yml", "ollama/ollama"),
     "terms": "Ollama (MIT). Each model you download carries its own licence, shown when you choose it."},
]

REQUIREMENT_FILES = ("requirements.txt", "requirements-added.txt")

_REFUSED = re.compile(r"\b(agpl|affero|sspl|server side public|proprietary|commercial|all rights reserved)\b", re.I)
_GPL = re.compile(r"\bgpl\b|general public licen[cs]e", re.I)
_WEAK = re.compile(r"\blgpl\b|lesser general|library general|\bmpl\b|mozilla public", re.I)
_PERMISSIVE = re.compile(r"\b(mit|bsd|apache|isc|psf|python software|upl|universal permissive|zlib|unlicense|"
                         r"0bsd|mit-0|historical permission|postgresql)\b", re.I)


def classify(licence: str) -> str:
    """'permissive', 'lgpl' (weak copyleft, fine as a library), 'refused' or 'unknown'."""
    text = (licence or "").strip()
    if not text:
        return "unknown"
    if _REFUSED.search(text):
        return "refused"
    if _WEAK.search(text):
        return "lgpl"
    if _GPL.search(text):
        return "refused"
    if _PERMISSIVE.search(text):
        return "permissive"
    return "unknown"


def _declared_licence(meta) -> str:
    expr = (meta.get("License-Expression") or "").strip()
    if expr:
        return expr
    lic = (meta.get("License") or "").strip()
    first = lic.splitlines()[0].strip() if lic else ""
    classifiers = [c.split("::")[-1].strip() for c in (meta.get_all("Classifier") or []) if c.startswith("License ::")]
    if first and len(first) <= 80 and classify(first) != "unknown":
        return first
    if classifiers:
        return " / ".join(classifiers)
    return first if len(first) <= 80 else ""


def requirements(root: str):
    """[(name, installed version or 'not installed', declared licence)] for every requirement of the tree."""
    import importlib.metadata as md
    out, seen = [], set()
    for fname in REQUIREMENT_FILES:
        path = os.path.join(root, fname)
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8"):
            line = line.split("#")[0].strip()
            if not line or line.startswith("-"):
                continue
            name = re.split(r"[<>=!~\[; ]", line)[0]
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            try:
                meta = md.metadata(name)
                out.append((name, md.version(name), _declared_licence(meta)))
            except md.PackageNotFoundError:
                out.append((name, "not installed", ""))
    return out


def licence_problems(reqs) -> list:
    problems = []
    for name, version, licence in reqs:
        kind = classify(licence)
        if version == "not installed":
            problems.append(f"{name}: its licence cannot be told -- it is not installed where the release runs")
        elif kind == "unknown":
            problems.append(f"{name} {version}: its licence cannot be told from the package ('{licence}')")
        elif kind == "refused":
            problems.append(f"{name} {version}: '{licence}' is a strong-copyleft or non-free licence")
    return problems


def check(root: str) -> list:
    problems = []
    listed = {v["path"] for v in VENDORED}
    static = os.path.join(root, "ui", "static")
    if os.path.isdir(static):
        for name in sorted(os.listdir(static)):
            rel = f"ui/static/{name}"
            if os.path.isdir(os.path.join(static, name)) and rel not in listed:
                problems.append(f"{rel}: vendored code not listed in VENDORED (tools/third_party_notices.py)")
    for v in VENDORED:
        if not os.path.isdir(os.path.join(root, v["path"])):
            continue
        for key in ("licence_file", "notices_file"):
            if v.get(key) and not os.path.exists(os.path.join(root, v[key])):
                problems.append(f"{v['name']}: {v[key]} is missing -- the licence must travel with the code")
    return problems + licence_problems(requirements(root))


def _present(root: str, marker) -> bool:
    import glob
    pattern, text = marker
    return any(text in open(p, encoding="utf-8").read() for p in glob.glob(os.path.join(root, pattern)))


def render(root: str, project: str = "MagnifyData") -> str:
    lines = [f"# Third-party notices -- {project}", "",
             f"{project} itself is under the licence in LICENSE. It includes, installs or uses the third-party "
             "software below, each under its own licence.", "",
             "## Included in this source tree", ""]
    for v in VENDORED:
        if not os.path.isdir(os.path.join(root, v["path"])):
            continue
        lines += [f"### {v['name']} {v['version']}", "",
                  f"- Where: `{v['path']}` -- {v['note']}",
                  f"- Licence: {v['licence']} -- {v['copyright']}",
                  f"- Source: {v['url']}",
                  f"- Licence text: `{v['licence_file']}`; notices for the components it includes: "
                  f"`{v['notices_file']}`", ""]
    lines += ["## Installed by the Docker image (Python packages)", "",
              "Installed from `requirements.txt` and `requirements-added.txt` when the image is built (each with its "
              "own dependencies, under their own licences). The version is the one this list was made with.", "",
              "| Package | Version | Licence |", "|---|---|---|"]
    lgpl = []
    for name, version, licence in requirements(root):
        lines.append(f"| {name} | {version} | {licence or 'unknown'} |")
        if classify(licence) == "lgpl":
            lgpl.append(name)
    if lgpl:
        lines += ["", f"Used as libraries, unmodified, under the GNU Lesser General Public Licence (or a similar "
                      f"weak-copyleft licence): {', '.join(lgpl)}. Their source is available from their projects."]
    parts = [p for p in IMAGE_PARTS if _present(root, p["marker"])]
    if parts:
        lines += ["", "## Fetched when the Docker setup is built or started", ""]
        for p in parts:
            lines.append(f"- **{p['name']}** -- {p['terms']}")
    return "\n".join(lines) + "\n"


def notice_text(project: str = "MagnifyData") -> str:
    return (f"{project}\n"
            f"Copyright (c) the {project} authors.\n\n"
            "This product includes software developed by third parties, among them the Monaco Editor\n"
            "(Copyright (c) 2016 - present Microsoft Corporation, MIT licence). The full list, with each licence,\n"
            "is in THIRD_PARTY_NOTICES.md.\n")


if __name__ == "__main__":
    here = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if "--check" in sys.argv:
        found = check(here)
        print("\n".join(found) if found else "No problems: every third-party part is listed with a usable licence.")
        sys.exit(1 if found else 0)
    print(render(here))

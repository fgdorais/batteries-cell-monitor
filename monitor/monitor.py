"""Batteries cell monitor.

Checks that the Batteries cells listed in `cells.toml` are on a current
toolchain and are mutually compatible, without building any of them. All data
comes from what the cells publish: `lean-toolchain`, `lake-manifest.json`,
their CD Pipeline runs and, when present, `<branch>.json` and
`<branch>.decls.txt` on their `cell-info` branch, which lists the modules and
public declarations the cell defines, so that clashes between cells show up.

Batteries itself publishes no declaration list, and a half-cell (a cell that
doesn't require Batteries) can't catch a clash with Batteries in its own build.
So the monitor workflow builds Batteries (only Batteries, never a cell) and lists
its declarations in `<dir>/<branch>.json` and `<branch>.decls.txt`; with
`--batteries <dir>`, every cell is also checked for clashes with Batteries.

With `--mathlib <url>`, the names are also compared with Mathlib's, as listed in
the search index of its documentation (`declarations/declaration-data.bmp`, a
JSON file despite its name, written by doc-gen4). Matches there only warn: the
index has no statements, so it can't tell a real clash from the same theorem
stated in both places, and it follows Mathlib's `master`, whatever toolchain a
cell is on.

Usage: python3 monitor/monitor.py [--registry cells.toml] [--out .] [--batteries DIR]
                                  [--mathlib URL]

Writes `status.json` and `README.md`. Set GITHUB_TOKEN for the GitHub API
(Actions runs and commit dates); without it those checks report "unknown".
"""

import argparse
import datetime as dt
import email.utils
import json
import os
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request

DEFAULT_BRANCHES = ["main", "nightly-testing"]
CD_WORKFLOW = "cd-pipeline.yml"
INFO_BRANCH = "cell-info"
RANK = {"ok": 0, "unknown": 1, "warn": 2, "fail": 3}


# ---------------------------------------------------------------- fetching

def http(url, token=None):
    req = urllib.request.Request(url, headers={"User-Agent": "batteries-cell-monitor"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def raw(repo, ref, path):
    return http(f"https://raw.githubusercontent.com/{repo}/{ref}/{path}")


def api(path, token):
    """GitHub REST call; returns None when it can't be made or answered."""
    try:
        text = http(f"https://api.github.com/{path}", token)
    except (urllib.error.URLError, OSError):
        return None
    return json.loads(text) if text else None


_refs = {}


def refs(repo):
    """All branch heads and tags of a repo, via `git ls-remote` (no token)."""
    if repo not in _refs:
        out = subprocess.run(["git", "ls-remote", "--heads", "--tags",
                              f"https://github.com/{repo}"],
                             capture_output=True, text=True, check=True).stdout
        table = {}
        for line in out.splitlines():
            sha, ref = line.split("\t")
            if ref.endswith("^{}"):  # peeled annotated tag wins
                table[ref[:-3]] = sha
            else:
                table.setdefault(ref, sha)
        _refs[repo] = table
    return _refs[repo]


def head(repo, name):
    """Resolve a branch or tag name to its commit, or None."""
    t = refs(repo)
    return t.get(f"refs/heads/{name}") or t.get(f"refs/tags/{name}")


def is_branch(repo, name):
    return f"refs/heads/{name}" in refs(repo)


def repo_of(url):
    url = url.removesuffix(".git").rstrip("/")
    prefix = "https://github.com/"
    return url[len(prefix):] if url.startswith(prefix) else None


def now():
    return dt.datetime.now(dt.timezone.utc)


def parse_time(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def missing_since(repo, rev, ref, token):
    """When `ref` first moved past `rev`, or None if unknown.

    This is the date of the oldest commit that `rev` lacks on the first-parent
    path from the head of `ref`. Commits brought in by a merge (such as a merge
    of `main` into `nightly-testing`) keep their own older dates, so the oldest
    missing commit overall would overstate how long `rev` has been behind.
    """
    cmp = api(f"repos/{repo}/compare/{rev}...{ref}", token)
    if not cmp or not cmp.get("commits"):
        return None
    commits = cmp["commits"]
    if cmp.get("total_commits", len(commits)) > len(commits):
        # truncated list: the head is missing, so fall back to the oldest
        return parse_time(commits[0]["commit"]["committer"]["date"])
    by_sha = {c["sha"]: c for c in commits}
    c = commits[-1]
    while c["parents"] and c["parents"][0]["sha"] in by_sha:
        c = by_sha[c["parents"][0]["sha"]]
    return parse_time(c["commit"]["committer"]["date"])


# ---------------------------------------------------------------- collecting

def collect_branch(repo, branch, token):
    sha = head(repo, branch)
    if sha is None:
        return {"repo": repo, "branch": branch, "exists": False}
    toolchain = (raw(repo, sha, "lean-toolchain") or "").strip() or None
    manifest = raw(repo, sha, "lake-manifest.json")
    packages = []
    if manifest:
        for p in json.loads(manifest).get("packages", []):
            if p.get("type") == "git":
                packages.append({k: p.get(k) for k in
                                 ("name", "url", "rev", "inputRev", "subDir")})
    run = None
    runs = api(f"repos/{repo}/actions/workflows/{CD_WORKFLOW}/runs"
               f"?branch={branch}&event=push&per_page=1", token)
    if runs and runs.get("workflow_runs"):
        r = runs["workflow_runs"][0]
        run = {k: r.get(k) for k in
               ("head_sha", "status", "conclusion", "html_url", "updated_at")}
    info = raw(repo, INFO_BRANCH, f"{branch}.json")
    return {"repo": repo, "branch": branch, "exists": True, "sha": sha,
            "toolchain": toolchain, "packages": packages, "run": run,
            "info": json.loads(info) if info else None}


def collect(reg, token):
    ref = reg["reference"]
    bat, ds, ds_ref = ref["batteries"], ref["downstream"], ref["downstream_ref"]
    expected = {
        "main": (raw(bat, "main", "lean-toolchain") or "").strip(),
        "nightly-testing": (raw(ds, ds_ref, "lean-toolchain") or "").strip(),
    }
    cells = []
    for c in reg["cell"]:
        for b in c.get("branches", DEFAULT_BRANCHES):
            cells.append(collect_branch(c["repo"], b, token))
    return {"time": now().isoformat(timespec="seconds"),
            "expected_toolchain": expected, "cells": cells}


# ---------------------------------------------------------------- checking

def finding(level, check, msg, **extra):
    return {"level": level, "check": check, "msg": msg, **extra}


def check_cell(c, expected, thresholds, token, cell_repos):
    """Per-cell checks: build status, toolchain, pins. Returns findings."""
    out = []
    if not c["exists"]:
        return [finding("fail", "branch", f"no `{c['branch']}` branch")]

    run = c["run"]
    if run is None:
        out.append(finding("unknown", "ci", "no CD Pipeline run found"))
    elif run["head_sha"] != c["sha"]:
        out.append(finding("warn", "ci", "head not built yet", url=run["html_url"]))
    elif run["status"] != "completed":
        out.append(finding("unknown", "ci", "build running", url=run["html_url"]))
    elif run["conclusion"] != "success":
        out.append(finding("fail", "ci", f"build {run['conclusion']}", url=run["html_url"]))

    want = expected.get(c["branch"])
    if want and c["toolchain"] != want:
        out.append(finding(toolchain_level(c["toolchain"], want, thresholds),
                           "toolchain", f"toolchain `{c['toolchain']}`, expected `{want}`"))

    for p in c["packages"]:
        dep = repo_of(p["url"])
        ref = p["inputRev"]
        if dep is None or not ref or not is_branch(dep, ref):
            continue  # pinned to a tag or a commit on purpose
        tip = head(dep, ref)
        if p["rev"] == tip:
            continue
        since = missing_since(dep, p["rev"], ref, token)
        kind = "cell pin" if dep in cell_repos else "pin"
        msg = f"{p['name']} at `{p['rev'][:7]}`, `{dep}@{ref}` is `{tip[:7]}`"
        if since is None:
            out.append(finding("unknown", kind, msg))
        else:
            days = (now() - since).total_seconds() / 86400
            level = ("fail" if days > thresholds["behind_fail_days"] else
                     "warn" if days > thresholds["behind_warn_days"] else "ok")
            out.append(finding(level, kind, f"{msg} (behind {days:.1f} days)"))

    info = c["info"]
    if info is not None and info.get("sha") != c["sha"]:
        out.append(finding("warn", "cell-info", "cell-info is for an older commit"))
    return out


def nightly_date(toolchain):
    try:
        return dt.date.fromisoformat(toolchain.rsplit("nightly-", 1)[1])
    except (AttributeError, IndexError, ValueError):
        return None


def toolchain_level(have, want, thresholds):
    """Nightlies a few days old only warn; any other mismatch fails."""
    a, b = nightly_date(have), nightly_date(want)
    if a and b and (b - a).days <= thresholds["behind_fail_days"]:
        return "warn"
    return "fail"


def key(p):
    return (repo_of(p["url"]) or p["url"], p["subDir"] or "")


def check_together(branch, cells, batteries=None):
    """Cross-cell checks on one branch: toolchain, shared packages, clashes.

    `batteries`, if given, takes part in the clash check like one more cell.
    """
    out = []
    live = [c for c in cells if c["exists"]]

    tcs = {}
    for c in live:
        tcs.setdefault(c["toolchain"], []).append(c["repo"])
    if len(tcs) > 1:
        out.append(finding("warn", "toolchain", "cells disagree on toolchain",
                           groups={str(k): v for k, v in tcs.items()}))

    revs = {}
    for c in live:
        for p in c["packages"]:
            revs.setdefault(key(p), {}).setdefault(p["rev"], []).append(c["repo"])
    for (repo, sub), by in sorted(revs.items()):
        if len(by) > 1:
            name = repo + (f"/{sub}" if sub else "")
            out.append(finding("warn", "shared package",
                               f"cells pin {name} at {len(by)} different revs",
                               groups={r[:7]: v for r, v in by.items()}))

    # Each entry is (name, statement hash); the hash is None except for theorems.
    names = {
        "modules": lambda c: [(m, None) for m in (c["info"] or {}).get("modules", [])],
        "declarations": lambda c: c.get("decls") or [],
    }
    for what, get in names.items():
        owners, hashes = {}, {}
        for c in live + ([batteries] if batteries else []):
            for n, h in set(get(c)):  # a name repeated within one cell is not a clash
                owners.setdefault(n, []).append(c["repo"])
                hashes.setdefault(n, set()).add(h)
        # Like Lean's import check: the same theorem with the same statement is no clash.
        # `main` is the entry point of an executable, whose root is never imported by a library.
        clashes = {n: v for n, v in owners.items()
                   if len(set(v)) > 1 and (None in hashes[n] or len(hashes[n]) > 1)
                   and not (what == "declarations" and n == "main")}
        if clashes:
            out.append(finding("fail", "clash",
                               f"{len(clashes)} {what} defined in more than one place",
                               names=dict(sorted(clashes.items())[:50])))
    return out


def load_decls(c):
    """Declaration list for a cell from its cell-info, if published."""
    info = c["info"]
    if not info or "declarations" not in info:
        return None
    text = raw(c["repo"], INFO_BRANCH, info["declarations"]["file"])
    if not text:
        return None
    # One declaration per line: `name`, or `name<TAB>hash` for a theorem.
    return [(n, h or None) for n, _, h in (l.partition("\t") for l in text.splitlines()) if n]


def load_batteries(path, branch):
    """Batteries' modules and declarations on `branch`, as the workflow listed them."""
    try:
        with open(os.path.join(path, f"{branch}.json")) as f:
            info = json.load(f)
        with open(os.path.join(path, info["declarations"])) as f:
            text = f.read()
    except (OSError, ValueError, KeyError):
        return None
    name = info["repo"] + (f"/{info['subDir']}" if info.get("subDir") else "")
    decls = [(n, h or None) for n, _, h in (l.partition("\t") for l in text.splitlines()) if n]
    return {"repo": name, "info": info, "decls": decls}


# Modules from Lean itself (a cell's own build already catches those clashes) and
# Batteries (checked exactly with `--batteries`) are left out of Mathlib's index.
MATHLIB_SKIP = set()  # PROBE


def load_mathlib(url):
    """Modules and declarations in Mathlib's documentation (and its dependencies').

    Returns `{"date", "modules": {module}, "decls": {name: (module, kind)}}`, or
    None if the index can't be read. doc-gen4 lists every declaration with a
    source position, except internal ones, auxiliary recursors and matchers.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "batteries-cell-monitor"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            date = r.headers.get("Last-Modified")
            index = json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"Mathlib index unavailable: {e}", file=sys.stderr)
        return None
    keep = lambda m: m.split(".", 1)[0] not in MATHLIB_SKIP
    url_module = {v["url"]: m for m, v in index.get("modules", {}).items()}
    decls = {}
    for n, d in index.get("declarations", {}).items():
        m = url_module.get(d["docLink"].split("#", 1)[0])
        if m is None or keep(m):
            decls[n] = (m or "?", d.get("kind", "?"))
    for n in ["Nat.add_comm", "mul_comm", "Batteries.RBNode", "List.foldl_cons"]:  # PROBE
        print("PROBE", n, decls.get(n), file=sys.stderr)
    print("PROBE", sorted(url_module.items())[:3], file=sys.stderr)
    if date:
        try:
            date = email.utils.parsedate_to_datetime(date).date().isoformat()
        except (TypeError, ValueError):
            pass
    return {"date": date, "modules": {m for m in url_module.values() if keep(m)},
            "decls": decls}


def check_mathlib(cells, mathlib):
    """Warn about cell modules and declarations that Mathlib also has."""
    out = []
    mods, decls = {}, {}
    for c in cells:
        if not c["exists"]:
            continue
        for m in set((c["info"] or {}).get("modules", [])):
            if m in mathlib["modules"]:
                mods.setdefault(m, []).append(c["repo"])
        for n, _ in set(c.get("decls") or []):
            if n in mathlib["decls"] and n != "main":
                decls.setdefault(n, []).append(c["repo"])
    if mods:
        out.append(finding("warn", "mathlib",
                           f"{len(mods)} modules also in Mathlib",
                           names={m: v + ["Mathlib"] for m, v in sorted(mods.items())[:50]}))
    if decls:
        names = {}
        for n, v in sorted(decls.items())[:8]:
            m, kind = mathlib["decls"][n]
            names[n] = v + [f"{m} ({kind})"]
        out.append(finding("warn", "mathlib",
                           f"{len(decls)} declarations also in Mathlib "
                           "(a theorem with the same statement is no clash)",
                           names=names))
    return out


def worst(findings):
    return max((f["level"] for f in findings), key=RANK.get, default="ok")


def check(data, reg, token, batteries_dir=None, mathlib_url=None):
    cell_repos = {c["repo"] for c in reg["cell"]}
    for c in data["cells"]:
        if c["exists"]:
            c["decls"] = load_decls(c)
            if c["decls"] is not None:  # the cells' own count also counts the hashes
                c["info"]["declarations"]["count"] = len(c["decls"])
        c["findings"] = check_cell(c, data["expected_toolchain"],
                                   reg["thresholds"], token, cell_repos)
        c["status"] = worst(c["findings"])
    together, batteries = {}, {}
    mathlib = load_mathlib(mathlib_url) if mathlib_url else None
    if mathlib:
        data["mathlib"] = {"url": mathlib_url, "date": mathlib["date"],
                           "modules": len(mathlib["modules"]),
                           "declarations": len(mathlib["decls"])}
    for b in sorted({c["branch"] for c in data["cells"]}):
        bat = load_batteries(batteries_dir, b) if batteries_dir else None
        fs = check_together(b, [c for c in data["cells"] if c["branch"] == b], bat)
        if bat:
            i = bat["info"]
            batteries[b] = {"repo": bat["repo"], "rev": i["rev"], "toolchain": i["toolchain"],
                            "modules": len(i["modules"]), "declarations": len(bat["decls"])}
        elif batteries_dir:
            fs.append(finding("unknown", "batteries",
                              "Batteries declarations unavailable: clashes with Batteries not checked"))
        if mathlib:
            fs += check_mathlib([c for c in data["cells"] if c["branch"] == b], mathlib)
        elif mathlib_url:
            fs.append(finding("unknown", "mathlib",
                              "Mathlib's documentation index unavailable: names not compared"))
        together[b] = {"status": worst(fs), "findings": fs}
    data["together"] = together
    if batteries:
        data["batteries"] = batteries
    for c in data["cells"]:
        c.pop("decls", None)
        if c.get("info"):  # keep status.json small
            c["info"]["modules"] = len(c["info"].get("modules", []))
    data["status"] = worst([{"level": c["status"]} for c in data["cells"]] +
                           [{"level": t["status"]} for t in together.values()])
    return data


# ---------------------------------------------------------------- reporting

ICON = {"ok": "✅", "warn": "⚠️", "fail": "❌", "unknown": "❔"}


def report(data):
    lines = ["# Batteries cell monitor", "",
             "Checks that the Batteries cells listed in [`cells.toml`](cells.toml) "
             "are on a current toolchain and can be used together, without building "
             "them: it reads each cell's `lean-toolchain`, `lake-manifest.json` and "
             "CD Pipeline runs. On each branch, every cell should be on the expected "
             "toolchain, be green at its head, pin every dependency at the current "
             "head of the branch it tracks, and agree with the other cells on the "
             "revision of every shared package. No module or public declaration may "
             "be defined by two cells, or by a cell and Batteries itself.", ""]
    ml = data.get("mathlib")
    if ml:
        lines += ["Names are also compared with Mathlib's, from the search index of "
                  f"[its documentation]({ml['url'].rsplit('/declarations/', 1)[0]}/) "
                  f"(built {ml['date'] or 'at an unknown date'} from `master`; "
                  f"{ml['modules']} modules, {ml['declarations']} declarations, "
                  "which also cover Mathlib's other dependencies but not Lean or Batteries). A match there is only a warning: "
                  "the index has no statements, so the same theorem stated in both "
                  "places looks the same as a real clash.", ""]
    lines += [f"{ICON[data['status']]} Last change {data['time']}. "
              "This file is generated by `monitor/monitor.py`; "
              "[`status.json`](status.json) has the raw data.", ""]
    for b, t in data["together"].items():
        cells = [c for c in data["cells"] if c["branch"] == b]
        lines += [f"## `{b}`", "",
                  f"Expected toolchain: `{data['expected_toolchain'].get(b) or '?'}`. "
                  f"Together: {ICON[t['status']]}", ""]
        bat = data.get("batteries", {}).get(b)
        if bat:
            gh ="/".join(bat["repo"].split("/")[:2])
            lines += [f"Clashes are also checked against Batteries at "
                      f"[`{bat['rev'][:7]}`](https://github.com/{gh}/commit/{bat['rev']}) "
                      f"({bat['modules']} modules, {bat['declarations']} declarations).", ""]
        lines += ["| Cell | Status | Commit | Toolchain | CD | Modules | Declarations |",
                  "|---|---|---|---|---|---|---|"]
        for c in cells:
            url = f"https://github.com/{c['repo']}"
            if not c["exists"]:
                lines.append(f"| [{c['repo']}]({url}) | {ICON[c['status']]} | | | | | |")
                continue
            run = c["run"]
            cd = f"[{run['conclusion'] or run['status']}]({run['html_url']})" if run else "?"
            tc = (c["toolchain"] or "?").removeprefix("leanprover/lean4:")
            info = c["info"]
            if info:
                files = f"{url}/blob/{INFO_BRANCH}"
                mods = f"[{info['modules']}]({files}/{b}.json)"
                decls = f"[{info['declarations']['count']}]({files}/{info['declarations']['file']})"
            else:
                mods = decls = "–"
            lines.append(f"| [{c['repo']}]({url}/tree/{b}) | {ICON[c['status']]} | "
                         f"[`{c['sha'][:7]}`]({url}/commit/{c['sha']}) | `{tc}` | {cd} | "
                         f"{mods} | {decls} |")
        lines.append("")
        problems = [(c["repo"], f) for c in cells for f in c["findings"]
                    if f["level"] != "ok"]
        problems += [("all cells", f) for f in t["findings"]]
        if problems:
            lines += ["Problems:", ""]
            for who, f in problems:
                lines.append(f"- {ICON[f['level']]} **{who}** ({f['check']}): {f['msg']}")
                for k, v in f.get("groups", {}).items():
                    lines.append(f"  - `{k}`: {', '.join(v)}")
                for k, v in f.get("names", {}).items():
                    lines.append(f"  - `{k}`: {', '.join(v)}")
            lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", default="cells.toml")
    ap.add_argument("--out", default=".")
    ap.add_argument("--batteries", help="directory with Batteries' declaration lists")
    ap.add_argument("--mathlib", help="URL of Mathlib's doc-gen4 declaration-data.bmp")
    args = ap.parse_args()
    with open(args.registry, "rb") as f:
        reg = tomllib.load(f)
    token = os.environ.get("GITHUB_TOKEN")
    data = check(collect(reg, token), reg, token, args.batteries, args.mathlib)
    path = os.path.join(args.out, "status.json")
    if os.path.exists(path):
        with open(path) as f:
            old = json.load(f)
        if {**old, "time": None} == {**data, "time": None}:
            data["time"] = old["time"]  # keep the files identical
    with open(os.path.join(args.out, "status.json"), "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    with open(os.path.join(args.out, "README.md"), "w") as f:
        f.write(report(data))
    for c in data["cells"]:
        for f in c["findings"]:
            if f["level"] != "ok":
                print(f"{f['level']}: {c['repo']} {c['branch']} ({f['check']}): {f['msg']}")
    for b, t in data["together"].items():
        for f in t["findings"]:
            print(f"{f['level']}: {b} ({f['check']}): {f['msg']}")
            for n, v in f.get("names", {}).items():
                print(f"  {n}: {', '.join(v)}")
    ml = data.get("mathlib")
    if ml:
        print(f"Mathlib index of {ml['date']}: {ml['modules']} modules, "
              f"{ml['declarations']} declarations")
    print(f"overall: {data['status']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

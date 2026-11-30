"""Deployment file to facilitate releases of custodian.

The package version is derived from git tags by setuptools-scm. To cut a release:

    invoke update-changelog
    git commit -am "Update changelog"
    invoke release
"""

import datetime as dt
import json
import os
import re
import subprocess
from glob import glob

import requests
from invoke import task
from monty.os import cd


def _today() -> str:
    return f"{dt.datetime.now(tz=dt.UTC):%Y.%-m.%-d}"


@task
def make_doc(ctx) -> None:
    with cd("docs"):
        ctx.run("touch index.rst")
        ctx.run("rm custodian.*.rst", warn=True)
        ctx.run("sphinx-apidoc --separate -P -M -d 7 -o . -f ../src/custodian")
        ctx.run("sphinx-build -M markdown . .")
        ctx.run("rm *.rst", warn=True)
        ctx.run("cp markdown/custodian*.md .")
        ctx.run("rm custodian*tests*.md", warn=True)
        for fn in glob("custodian*.md"):
            with open(fn) as file:
                lines = [line.rstrip() for line in file if "Submodules" not in line]
            if fn == "custodian.md":
                preamble = ["---", "layout: default", "title: API Documentation", "nav_order: 6", "---", ""]
            else:
                preamble = ["---", "layout: default", "title: " + fn, "nav_exclude: true", "---", ""]
            with open(fn, "w") as file:
                file.write("\n".join(preamble + lines))
        ctx.run("rm -r markdown doctrees", warn=True)


@task
def update_doc(ctx) -> None:
    make_doc(ctx)
    ctx.run("git add .", warn=True)
    ctx.run('git commit -a -m "Update dev docs"', warn=True)
    ctx.run("git push", warn=True)


@task
def release_github(ctx, version) -> None:
    payload = {
        "tag_name": f"v{version}",
        "target_commitish": "master",
        "name": f"v{version}",
        "body": "See changes at https://materialsproject.github.io/custodian",
        "draft": False,
        "prerelease": False,
    }
    response = requests.post(
        "https://api.github.com/repos/materialsproject/custodian/releases",
        data=json.dumps(payload),
        headers={"Authorization": "token " + os.environ["GITHUB_RELEASES_TOKEN"]},
    )
    print(response.text)


@task
def test(ctx) -> None:
    ctx.run("pytest custodian")


@task
def update_changelog(ctx, version=None, sim=False) -> None:
    """
    Create a preliminary change log using the git logs.

    :param ctx:
    """
    version = version or _today()
    last_tag = subprocess.check_output(["git", "describe", "--tags", "--abbrev=0"], text=True).strip()
    print(f"Getting all commits since {last_tag}")
    output = subprocess.check_output(["git", "log", "--pretty=format:%s", f"{last_tag}..HEAD"])
    lines = []
    misc = []
    for line in output.decode("utf-8").strip().split("\n"):
        m = re.search(r"\(\#(\d+)\)", line)
        if m:
            pr_number = m.group(1)
            pr_name = m.group().rsplit(r"\(", 1)[0]
            response = requests.get(f"https://api.github.com/repos/materialsproject/custodian/pulls/{pr_number}")
            try:
                dct = response.json()
                contrib = dct["user"]["login"]
                lines.append(f"* PR #{pr_number} from @{contrib} {pr_name}")
                if "body" in response.json():
                    for ll in response.json()["body"].split("\n"):
                        ll = ll.strip()
                        if ll in {"", "## Summary"}:
                            continue
                        if ll.startswith(("## Checklist", "## TODO")):
                            break
                        lines.append(f"    {ll}")
            except:
                pass
        else:
            misc.append("- " + line)
    with open("docs/changelog.md") as file:
        contents = file.read()
    head = "# Change Log"
    i = contents.find(head)
    i += len(head)

    contents = contents[0:i] + f"\n\n## {version}\n" + "\n".join(lines) + contents[i:]
    if not sim:
        with open("docs/changelog.md", "w") as file:
            file.write(contents)
        ctx.run("open docs/changelog.md")
    else:
        print(contents)
    print("The following commit messages were not included...")
    print("\n".join(misc))


@task
def release(ctx, version=None) -> None:
    """Update docs, tag the release and publish it on GitHub.

    Publishing the GitHub release triggers the PyPI workflow, which builds from the tag.

    Args:
        ctx (invoke.Context): The context object.
        version (str, optional): Release version in YYYY.M.D format. Defaults to today's date.
    """
    version = version or _today()
    if not re.fullmatch(r"\d{4}\.\d{1,2}\.\d{1,2}", version):
        raise ValueError("Version must use the YYYY.M.D calendar format")
    tag = f"v{version}"
    if subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], check=False).returncode == 0:
        raise RuntimeError(f"Tag {tag} already exists")

    update_doc(ctx)
    # Untracked files cannot affect the tagged commit, so only tracked changes block a release.
    git_status = ["git", "status", "--porcelain", "--untracked-files=no"]
    if subprocess.run(git_status, check=True, capture_output=True, text=True).stdout:
        raise RuntimeError("Commit or stash all changes before creating a release tag")

    ctx.run(f"git tag {tag}")
    ctx.run(f"git push origin {tag}")
    release_github(ctx, version)

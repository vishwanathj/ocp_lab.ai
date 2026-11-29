"""Tests for the pre-commit hook in .githooks/ and `make setup` (issue #8).

Each test copies the files the hook needs into a throwaway git repository and commits there with a
fake container engine first in line. Each "blocked" test also checks why it was blocked, so a missing
tool can't pass for a working hook. Tokens are generated at run time.
"""

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from fake_secrets import fake_offline_token

ROOT = Path(__file__).resolve().parents[2]
FILES = ["Makefile", "Containerfile", "requirements-dev.txt", ".gitleaks.toml",
         ".githooks/pre-commit", "tools/scan_secrets.sh"]

FAKE_ENGINE = '''#!/usr/bin/env python3
"""Fake podman/docker. With FAKE_ENGINE_BROKEN set, every call fails like an engine that can't start."""
import os, shutil, subprocess, sys

if os.environ.get("FAKE_ENGINE_BROKEN"):
    sys.exit("fake engine: cannot connect to the container service")
args = sys.argv[1:]

# `make` checks the image exists, and builds it if not: pretend it's there.
if args[:2] == ["image", "inspect"] or args[0] == "build":
    sys.exit(0)

# `run [options] IMAGE COMMAND...`: run COMMAND here, with each -v mount mapped back to its source.
# Like a real container, COMMAND sees none of the caller's environment, only what -e passes in:
# git gives a hook variables such as GIT_INDEX_FILE, and a container doesn't inherit them.
assert args[0] == "run", args
mounts, env, env_args, i = {}, {"PATH": os.environ["PATH"], "HOME": "/nonexistent"}, [], 1
stdin = subprocess.DEVNULL  # a container gets the caller's standard input only with -i
while args[i].startswith("-"):
    if args[i] == "--rm":
        i += 1
    elif args[i] == "-i":
        stdin = None
        i += 1
    elif args[i] == "-v":
        source, target = args[i + 1].split(":")[:2]
        mounts[target] = source
        i += 2
    elif args[i] == "-e":
        env_args.append(args[i + 1])
        i += 2
    else:
        sys.exit(f"fake engine: unknown option {args[i]} in {args}")
command = args[i + 1:]  # args[i] is the image

# With FAKE_ENGINE_STALE set to a folder, the container sees the checkout the way podman's file share on
# a Mac can (issue #46): files git has just created are there, but the files it rewrites in place (the
# index, a branch) are the older copies found in that folder, at the same paths.
stale = os.environ.get("FAKE_ENGINE_STALE")
if stale:
    view = os.path.join(os.path.dirname(stale), "container-view")
    shutil.rmtree(view, ignore_errors=True)
    shutil.copytree(mounts["/work"], view, symlinks=True)
    shutil.copytree(stale, view, dirs_exist_ok=True)
    mounts["/work"] = view

def local(arg):
    for target, source in mounts.items():
        if arg == target or arg.startswith(target + "/"):
            return source + arg[len(target):]
    # This fake runs on the host, so it could open any host path; a real container can't. Refuse,
    # or a host path handed to the container (say, GIT_INDEX_FILE) would work here and not there.
    if arg.startswith("/"):
        sys.exit(f"fake engine: {arg} isn't inside a mounted directory, so a container can't see it")
    return arg

for arg in env_args:  # mapped after every -v is known
    key, _, value = arg.partition("=")
    env[key] = local(value)
command = [local(a) for a in command]
os.chdir(mounts["/work"])
# With FAKE_ENGINE_STDIN_DAMAGE set to "K:N", standard input arrives cut after K bytes and filled with N
# zeros, as if damaged on the way into the container.
damage = os.environ.get("FAKE_ENGINE_STDIN_DAMAGE")
if damage and stdin is None:
    keep, zeros = map(int, damage.split(":"))
    data = sys.stdin.buffer.read()[:keep] + bytes(zeros)
    sys.exit(subprocess.run(command, env=env, input=data).returncode)
sys.exit(subprocess.run(command, env=env, stdin=stdin).returncode)
'''


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    for name in FILES:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, repo / name)
    engine = tmp_path / "bin" / "podman"
    engine.parent.mkdir()
    engine.write_text(FAKE_ENGINE)
    engine.chmod(engine.stat().st_mode | stat.S_IXUSR)
    env = {
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        "HOME": str(tmp_path), "PATH": "/usr/local/bin:/usr/bin:/bin", "ENGINE": str(engine),
    }
    run(repo, env, "git", "init", "-q", "-b", "main")
    return repo, env


@pytest.fixture
def no_engine_path(tmp_path):
    """A PATH with the tools the hook needs but no podman or docker, whatever the machine has."""
    bin_dir = tmp_path / "no-engine-bin"
    bin_dir.mkdir()
    for tool in ["git", "make", "sh", "cat", "cut", "grep", "awk"]:
        (bin_dir / tool).symlink_to(shutil.which(tool))
    return str(bin_dir)


def run(repo, env, *args):
    result = subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True)
    result.output = result.stdout + result.stderr
    return result


def setup(repo, env):
    # A fail-closed test must not pass just because the hook was never turned on.
    result = run(repo, env, "make", "setup")
    assert result.returncode == 0, result.output


def commit(repo, env, name, text):
    (repo / name).write_text(text)
    assert run(repo, env, "git", "add", name).returncode == 0
    return run(repo, env, "git", "commit", "-q", "-m", f"add {name}")


def commits(repo, env):
    return run(repo, env, "git", "rev-list", "--all", "--count").stdout.strip()


def test_make_with_no_target_shows_the_help(repo):
    # The Makefile's empty rule for itself (issue #48) comes first, and make runs the first rule it reads.
    repo, env = repo
    result = run(repo, env, "make")
    assert result.returncode == 0, result.output
    assert re.search(r"^  secrets-staged +Scan what is staged", result.output, re.M), result.output


def test_make_setup_points_git_at_the_hooks(repo):
    repo, env = repo
    setup(repo, env)
    assert run(repo, env, "git", "config", "core.hooksPath").stdout.strip() == ".githooks"


def test_make_setup_works_without_podman_or_docker(repo, no_engine_path):
    # setup only changes git config, so it mustn't need a container engine.
    repo, env = repo
    env = {**env, "PATH": no_engine_path}
    del env["ENGINE"]
    setup(repo, env)
    assert run(repo, env, "git", "config", "core.hooksPath").stdout.strip() == ".githooks"


def test_the_hook_is_executable():
    assert os.access(ROOT / ".githooks" / "pre-commit", os.X_OK)


def test_the_hook_blocks_a_commit_with_a_token(repo):
    repo, env = repo
    setup(repo, env)
    result = commit(repo, env, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
    assert commits(repo, env) == "0"


@pytest.mark.parametrize("how", ["commit -a", "commit <file>"])
def test_the_hook_blocks_a_token_committed_without_git_add(repo, how):
    # `git commit -a` and `git commit <file>` stage into a temporary index, which git names in
    # GIT_INDEX_FILE; the scan in the container must read that one, not .git/index.
    repo, env = repo
    setup(repo, env)
    # A clean first commit, so vars.yml is tracked and `commit -a` picks up the change to it.
    assert commit(repo, env, "vars.yml", "name: clean\n").returncode == 0
    (repo / "vars.yml").write_text(f"offline_token: {fake_offline_token()}\n")
    args = ["-a"] if how == "commit -a" else ["vars.yml"]
    result = run(repo, env, "git", "commit", "-q", "-m", "change vars", *args)
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
    assert commits(repo, env) == "1"


@pytest.mark.parametrize("how", ["marked binary", "nul byte"])
def test_the_hook_blocks_a_token_in_a_file_git_treats_as_binary(repo, how):
    # git shows no contents for such a file (issue #34); the hook must read it anyway.
    repo, env = repo
    setup(repo, env)
    token_line = f"offline_token: {fake_offline_token()}\n"
    if how == "marked binary":
        (repo / ".gitattributes").write_text("*.env binary\n")
        assert run(repo, env, "git", "add", ".gitattributes").returncode == 0
        result = commit(repo, env, "creds.env", token_line)
    else:
        result = commit(repo, env, "notes.txt", "first line \x00\n" + token_line)
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
    assert commits(repo, env) == "0"


def test_the_hook_blocks_a_token_in_a_binary_file_committed_with_commit_a(repo):
    # `git commit -a` stages into a temporary index (GIT_INDEX_FILE), which the scan must read.
    repo, env = repo
    setup(repo, env)
    assert commit(repo, env, "notes.txt", "first line \x00\nclean\n").returncode == 0
    (repo / "notes.txt").write_text(f"first line \x00\noffline_token: {fake_offline_token()}\n")
    result = run(repo, env, "git", "commit", "-q", "-a", "-m", "change notes")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
    assert commits(repo, env) == "1"


# On a Mac, podman's containers see the checkout through a file share, which can hand them the copy of a
# file from a few seconds before (issue #46). The hook must scan the index and last commit git has now.

def stale_view(repo, *paths):
    """A folder for FAKE_ENGINE_STALE: today's copies of `paths` (relative to .git), as they are now."""
    stale = repo.parent / "stale"
    for path, copy_as in paths:
        (stale / ".git" / copy_as).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo / ".git" / path, stale / ".git" / copy_as)
    return str(stale)


@pytest.mark.parametrize("how", ["commit -a", "git add, then commit"])
def test_the_hook_blocks_a_token_when_the_container_sees_an_older_index(repo, how):
    repo, env = repo
    setup(repo, env)
    assert commit(repo, env, "vars.yml", "name: clean\n").returncode == 0
    # The index as the last commit left it, under both names git gives it: `git commit -a` writes
    # the next one as .git/index.lock.
    env = {**env, "FAKE_ENGINE_STALE": stale_view(repo, ("index", "index"), ("index", "index.lock"))}
    (repo / "vars.yml").write_text(f"name: clean\noffline_token: {fake_offline_token()}\n")
    if how == "commit -a":
        result = run(repo, env, "git", "commit", "-q", "-a", "-m", "change vars")
    else:
        assert run(repo, env, "git", "add", "vars.yml").returncode == 0
        result = run(repo, env, "git", "commit", "-q", "-m", "change vars")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
    assert commits(repo, env) == "1"


def test_the_hook_blocks_a_token_when_the_container_sees_an_older_last_commit(repo):
    # Scanned against an older last commit, a token that it held, then a later commit removed, and this
    # one brings back, would look unchanged.
    repo, env = repo
    token_line = f"offline_token: {fake_offline_token()}\n"
    assert commit(repo, env, "vars.yml", token_line).returncode == 0  # before the hook is on
    setup(repo, env)
    env = {**env, "FAKE_ENGINE_STALE": stale_view(repo, ("refs/heads/main", "refs/heads/main"))}
    assert commit(repo, env, "vars.yml", "name: clean\n").returncode == 0
    (repo / "vars.yml").write_text(token_line)
    result = run(repo, env, "git", "commit", "-q", "-a", "-m", "bring the token back")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
    assert commits(repo, env) == "2"


def test_the_hook_blocks_a_token_in_the_first_commit_of_a_new_branch_when_the_container_sees_the_old_one(repo):
    # A new (orphan) branch has no last commit yet; seen from the container, HEAD may still be the old
    # branch, which holds the token already, so compared with it nothing would look added.
    repo, env = repo
    assert commit(repo, env, "vars.yml", f"offline_token: {fake_offline_token()}\n").returncode == 0
    setup(repo, env)
    env = {**env, "FAKE_ENGINE_STALE": stale_view(repo, ("HEAD", "HEAD"))}
    assert run(repo, env, "git", "checkout", "-q", "--orphan", "fresh").returncode == 0
    result = run(repo, env, "git", "commit", "-q", "-m", "first commit on fresh")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
    assert run(repo, env, "git", "rev-parse", "-q", "--verify", "fresh").returncode != 0


def test_the_hook_refuses_in_a_worktree(repo, tmp_path):
    # A worktree's git data is in the main repository, outside what the container sees.
    repo, env = repo
    setup(repo, env)
    assert run(repo, env, "git", "add", ".").returncode == 0
    assert run(repo, env, "git", "commit", "-q", "--no-verify", "-m", "the hook and its files").returncode == 0
    worktree = tmp_path / "wt"
    assert run(repo, env, "git", "worktree", "add", "-q", str(worktree)).returncode == 0
    result = commit(worktree, env, "playbook.yml", "name: clean\n")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert "outside this checkout" in result.output, result.output


@pytest.mark.parametrize("how", ["--shared", "--reference"])
def test_the_hook_refuses_in_a_clone_that_borrows_another_ones_objects(repo, tmp_path, how):
    # Such a clone keeps reading objects from the other one, which the container can't see; trying again
    # wouldn't help, so the hook says why.
    repo, env = repo
    assert run(repo, env, "git", "add", ".").returncode == 0
    assert run(repo, env, "git", "commit", "-q", "-m", "the hook and its files").returncode == 0
    clone = tmp_path / "borrowing"
    if how == "--shared":
        args = ["--shared", str(repo)]
    else:  # borrowing from one clone while cloning another
        assert run(repo, env, "git", "clone", "-q", str(repo), str(tmp_path / "origin")).returncode == 0
        args = ["--reference", str(repo), str(tmp_path / "origin")]
    assert run(repo, env, "git", "clone", "-q", *args, str(clone)).returncode == 0
    setup(clone, env)
    result = commit(clone, env, "playbook.yml", "name: clean\n")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert "outside this checkout" in result.output, result.output


@pytest.mark.parametrize("where", ["the user's config", "git -c"])
@pytest.mark.parametrize("staged", ["a token", "a clean file"])
def test_the_hook_works_with_a_blank_checksum_set_outside_the_repository(repo, where, staged):
    # feature.manyFiles in ~/.gitconfig, or `git -c index.skipHash=true`: git leaves the index's checksum
    # blank, and the container, which sees only the checkout, can't tell from the repository's config.
    repo, env = repo
    setup(repo, env)
    assert commit(repo, env, "README", "base\n").returncode == 0
    if where == "the user's config":
        (Path(env["HOME"]) / ".gitconfig").write_text("[feature]\n\tmanyFiles = true\n")
        args = []
    else:
        args = ["-c", "index.skipHash=true"]
    text = f"offline_token: {fake_offline_token()}\n" if staged == "a token" else "name: clean\n"
    (repo / "vars.yml").write_text(text)
    assert run(repo, env, "git", *args, "add", "vars.yml").returncode == 0
    result = run(repo, env, "git", *args, "commit", "-q", "-m", "add vars.yml")
    if staged == "a token":
        assert result.returncode != 0
        assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
        assert commits(repo, env) == "1"
    else:
        assert result.returncode == 0, result.output
        assert commits(repo, env) == "2"


def test_the_hook_blocks_a_token_when_the_index_is_damaged_on_the_way_to_the_container(repo):
    # With index.skipHash, git writes no checksum, and an index filled with zeros from inside its last
    # entry's object ID reads, without a word from git, as the index minus that file: here, the token.
    # The hook sends git's hash of the index with it.
    repo, env = repo
    setup(repo, env)
    assert run(repo, env, "git", "config", "index.skipHash", "true").returncode == 0
    assert commit(repo, env, "README", "base\n").returncode == 0
    (repo / "vars.yml").write_text(f"offline_token: {fake_offline_token()}\n")
    assert run(repo, env, "git", "add", "vars.yml").returncode == 0
    index = (repo / ".git" / "index").read_bytes()
    object_id = index.rindex(b"vars.yml") - 2 - 20
    env = {**env, "FAKE_ENGINE_STDIN_DAMAGE": f"{object_id + 1}:20"}
    result = run(repo, env, "git", "commit", "-q", "-m", "add vars.yml")
    assert result.returncode != 0
    assert "scan cannot run" in result.output, result.output
    assert commits(repo, env) == "1"


@pytest.mark.parametrize("how", ["--allow-empty", "--amend"])
def test_the_hook_lets_a_commit_through_after_a_blank_checksum_setting_is_turned_off(repo, how):
    # git rewrites the index only when it changes, so one written while feature.manyFiles was on keeps
    # its blank checksum after the setting is gone.
    repo, env = repo
    setup(repo, env)
    gitconfig = Path(env["HOME"]) / ".gitconfig"
    gitconfig.write_text("[feature]\n\tmanyFiles = true\n")
    assert commit(repo, env, "README", "base\n").returncode == 0
    gitconfig.unlink()
    result = run(repo, env, "git", "commit", "-q", how, "-m", "next")
    assert result.returncode == 0, result.output


def test_the_hook_lets_a_clean_commit_through_after_a_committed_token(repo):
    # The scan compares with the last commit the hook names; with none, it would read the token again.
    repo, env = repo
    assert commit(repo, env, "vars.yml", f"offline_token: {fake_offline_token()}\n").returncode == 0
    setup(repo, env)
    result = commit(repo, env, "playbook.yml", "name: clean\n")
    assert result.returncode == 0, result.output
    assert commits(repo, env) == "2"


@pytest.mark.parametrize("variable", ["HEAD_COMMIT", "STDIN_INDEX", "INDEX_HASH"])
def test_make_secrets_staged_by_hand_ignores_the_hooks_settings_in_the_environment(repo, variable):
    # Only the hook passes these, on make's command line. Taken from the environment, a stale last
    # commit could hide a token, and STDIN_INDEX would read the terminal instead of the index.
    repo, env = repo
    token_line = f"offline_token: {fake_offline_token()}\n"
    assert commit(repo, env, "README", "base\n").returncode == 0
    assert run(repo, env, "git", "switch", "-q", "-c", "other").returncode == 0
    assert commit(repo, env, "vars.yml", token_line).returncode == 0  # the hook isn't on yet
    other = run(repo, env, "git", "rev-parse", "HEAD").stdout.strip()
    assert run(repo, env, "git", "switch", "-q", "main").returncode == 0
    (repo / "vars.yml").write_text(token_line)
    assert run(repo, env, "git", "add", "vars.yml").returncode == 0
    env = {**env, variable: {"HEAD_COMMIT": other, "STDIN_INDEX": "1", "INDEX_HASH": "0" * 40}[variable]}
    result = run(repo, env, "make", "--no-print-directory", "-s", "secrets-staged")
    assert result.returncode != 0
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output


# make reads its options from these variables in the environment, and git passes the caller's
# environment on to the hook: say, a `git commit` in a recipe of `make -i` (issue #48). Each one below let
# a token through: i, -i and --ignore-errors ignore the scan's failure, n and t skip the scan, and a
# variable (on its own, or with e from the environment) replaces the Makefile's way of running it.
# GNUMAKEFLAGS needs make 4, as in the dev container (a Mac has 3.81). MFLAGS and MAKELEVEL let nothing
# through today, but make sets them for every command it runs.
MAKE_SETTINGS = {
    "MAKEFLAGS=i": {"MAKEFLAGS": "i"},
    "MAKEFLAGS=-i": {"MAKEFLAGS": "-i"},
    "MAKEFLAGS=--ignore-errors": {"MAKEFLAGS": "--ignore-errors"},
    "MAKEFLAGS=n": {"MAKEFLAGS": "n"},
    "MAKEFLAGS=t": {"MAKEFLAGS": "t"},
    "a variable in MAKEFLAGS": {"MAKEFLAGS": "RUN=true"},
    "MAKEFLAGS=e, with a variable": {"MAKEFLAGS": "e", "RUN": "true"},
    "GNUMAKEFLAGS=i": {"GNUMAKEFLAGS": "i"},
    "MFLAGS=-i": {"MFLAGS": "-i"},
    "MAKEFILES": {"MAKEFILES": "{extra}"},  # {extra}: a file of make settings, made by the test
    "MAKELEVEL": {"MAKELEVEL": "1"},
}


@pytest.mark.parametrize("setting", MAKE_SETTINGS)
@pytest.mark.parametrize("staged", ["a token", "a clean file"])
def test_the_hook_ignores_makes_own_settings_in_the_environment(repo, tmp_path, setting, staged):
    # The clean file shows the hook clears them rather than refusing to run with them set.
    repo, env = repo
    setup(repo, env)
    extra = tmp_path / "extra.mk"  # what MAKEFILES names, read before the Makefile
    extra.write_text("override RUN = true\n")
    env = {**env, **{k: v.format(extra=extra) for k, v in MAKE_SETTINGS[setting].items()}}
    if staged == "a token":
        result = commit(repo, env, "vars.yml", f"offline_token: {fake_offline_token()}\n")
        assert result.returncode != 0
        assert "commit blocked" in result.output
        assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
        assert commits(repo, env) == "0"
    else:
        result = commit(repo, env, "vars.yml", "name: clean\n")
        assert result.returncode == 0, result.output
        assert commits(repo, env) == "1"


@pytest.mark.parametrize("target", ["secrets-staged", "secrets"])
def test_make_ignores_shellflags_in_the_environment(repo, target):
    # make 4 reads .SHELLFLAGS from the environment, and `-c true` turns every recipe into "do nothing".
    # git runs the hook with /bin/sh: dash (as in the dev container) drops names with a dot, bash (Fedora,
    # RHEL, Arch) passes them on. So make runs here without a shell in between (review of #48). CI runs
    # `make secrets`, so the token is committed for that one, before the hook is on.
    repo, env = repo
    token_line = f"offline_token: {fake_offline_token()}\n"
    if target == "secrets":
        assert commit(repo, env, "vars.yml", token_line).returncode == 0
    else:
        (repo / "vars.yml").write_text(token_line)
        assert run(repo, env, "git", "add", "vars.yml").returncode == 0
    env = {**env, ".SHELLFLAGS": "-c true"}
    result = run(repo, env, "make", "--no-print-directory", "-s", target)
    assert result.returncode != 0
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output


@pytest.mark.parametrize("name", ["GNUmakefile", "makefile", "Makefile.sh"])
def test_the_hook_reads_only_the_projects_makefile(repo, name):
    # make reads GNUmakefile, then makefile, before Makefile: one added to the checkout (by a pull
    # request, say) would replace the scan for every clone (review of #48). On a Mac, makefile and
    # Makefile are the same file. A Makefile.sh newer than the Makefile, as a checkout or pull leaves
    # it, is copied over the Makefile by a built-in rule before make reads it (review of the fix).
    repo, env = repo
    if (repo / name).exists():
        pytest.skip(f"{name} is Makefile on this filesystem")
    setup(repo, env)
    makefile = (repo / "Makefile").read_text()
    (repo / name).write_text("secrets-staged:\n\t@true\n")
    # The Makefile older, not the other file newer: a file from the future makes make remake it in a loop.
    earlier = (repo / name).stat().st_mtime - 60
    os.utime(repo / "Makefile", (earlier, earlier))
    result = commit(repo, env, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert re.search(r"^RuleID:\s+offline-token$", result.output, re.M), result.output
    assert commits(repo, env) == "0"
    assert (repo / name).exists(), "the hook must not delete it: the file is the user's"
    assert (repo / "Makefile").read_text() == makefile


def test_the_hook_lets_a_clean_commit_through_with_an_index_larger_than_a_pipe_holds(repo):
    # 2,000 files make an index of about 150 KiB, more than a pipe passes at once (64 KiB on Linux):
    # all of it must reach the scan, or every commit in a larger repository would be blocked.
    repo, env = repo
    setup(repo, env)
    (repo / "many").mkdir()
    for i in range(2000):
        (repo / "many" / f"file-{i:04}.txt").write_text(f"line {i}\n")
    assert run(repo, env, "git", "add", "many").returncode == 0
    assert (repo / ".git" / "index").stat().st_size > 64 * 1024
    result = run(repo, env, "git", "commit", "-q", "-m", "add many files")
    assert result.returncode == 0, result.output
    assert commits(repo, env) == "1"


def test_the_hook_lets_a_clean_commit_through_when_the_container_sees_older_copies(repo):
    # Passes today; it guards against a fix that blocks every commit on a Mac.
    repo, env = repo
    setup(repo, env)
    assert commit(repo, env, "vars.yml", "name: clean\n").returncode == 0
    env = {**env, "FAKE_ENGINE_STALE": stale_view(
        repo, ("index", "index"), ("index", "index.lock"), ("refs/heads/main", "refs/heads/main"))}
    (repo / "vars.yml").write_text("name: clean\nlevel: 2\n")
    result = run(repo, env, "git", "commit", "-q", "-a", "-m", "change vars")
    assert result.returncode == 0, result.output
    assert commits(repo, env) == "2"


def test_the_hook_blocks_a_commit_when_git_reports_a_problem_during_the_scan(repo):
    # gitleaks would say "no leaks found" and exit 0 (issue #42); the hook must block instead.
    repo, env = repo
    setup(repo, env)
    (repo / "vars.yml").write_text(f"offline_token: {fake_offline_token()}\n")
    assert run(repo, env, "git", "add", "vars.yml").returncode == 0
    (repo / ".gitattributes").write_text("*.yml -!x\n")  # after `git add`, so only the scan sees it
    result = run(repo, env, "git", "commit", "-q", "-m", "add vars.yml")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert "scan cannot run" in result.output, result.output
    # git's message as the scan passes it on ([git] ...), so the user knows what to fix.
    assert re.search(r"\[git\].*is not a valid attribute name", result.output), result.output
    assert commits(repo, env) == "0"


def test_the_hook_lets_a_clean_commit_through(repo):
    repo, env = repo
    setup(repo, env)
    result = commit(repo, env, "playbook.yml", "offline_token: \"{{ lookup('env', 'OFFLINE_TOKEN') }}\"\n")
    assert result.returncode == 0, result.output
    assert commits(repo, env) == "1"


def test_the_hook_fails_closed_when_the_container_cant_run(repo):
    repo, env = repo
    setup(repo, env)
    env = {**env, "FAKE_ENGINE_BROKEN": "1"}
    result = commit(repo, env, "playbook.yml", "name: clean\n")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert "cannot connect to the container service" in result.output, result.output
    assert commits(repo, env) == "0"


def test_the_hook_fails_closed_without_podman_or_docker(repo, no_engine_path):
    repo, env = repo
    setup(repo, env)
    env = {**env, "PATH": no_engine_path}
    del env["ENGINE"]
    result = commit(repo, env, "playbook.yml", "name: clean\n")
    assert result.returncode != 0
    assert "commit blocked" in result.output
    assert "Neither podman nor docker was found" in result.output, result.output
    assert commits(repo, env) == "0"

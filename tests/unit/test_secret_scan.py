"""Tests for tools/scan_secrets.sh, the gitleaks scan behind the pre-commit hook and CI (issue #8).

Each test builds a throwaway git repository and scans it with the project's real .gitleaks.toml.
A "blocked" test also checks which rule fired: a crash or a bad config fails the scan too, and the
fake token would be caught by gitleaks' built-in rules even if the project's own rule were missing.

The scanner's contract: exit 0 when nothing is found; exit 1 and print one finding record per secret,
with a `RuleID:` line (gitleaks' verbose report) and the secret redacted. If the scan can't read the
changes (git can't read the repository or the index, or reports a problem while gitleaks reads them),
exit 2 with "scan cannot run": gitleaks itself would report "no leaks found" and exit 0.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from fake_secrets import GIT_ENV, fake_offline_token, fake_pull_secret, git

ROOT = Path(__file__).resolve().parents[2]
SCAN = ROOT / "tools" / "scan_secrets.sh"


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    return tmp_path


def stage(repo, name, text):
    (repo / name).write_text(text)
    git(repo, "add", name)


def commit(repo, name, text):
    stage(repo, name, text)
    git(repo, "commit", "-q", "--no-verify", "-m", f"add {name}")


def scan(repo, *flags, env=None):
    env = {**GIT_ENV, **(env or {})}
    result = subprocess.run([str(SCAN), *flags, str(repo)], env=env, capture_output=True, text=True)
    result.output = result.stdout + result.stderr
    return result


def assert_blocked_by(result, rule):
    assert result.returncode == 1, result.output
    # A finding record, not just the rule's name: an error message could mention the rule too.
    assert re.search(rf"^RuleID:\s+{rule}$", result.output, re.M), f"no {rule} finding:\n{result.output}"


def assert_passes(result):
    assert result.returncode == 0, result.output


# The project's own rules

@pytest.mark.parametrize("line", [
    "offline_token: {token}",
    "export OFFLINE_TOKEN={token}",
    'offline_token = "{token}"',
])
def test_a_staged_offline_token_is_blocked_by_the_project_rule(repo, line):
    stage(repo, "vars.yml", line.format(token=fake_offline_token()) + "\n")
    assert_blocked_by(scan(repo, "--staged"), "offline-token")


def test_a_staged_pull_secret_is_blocked_by_the_project_rule(repo):
    stage(repo, "pull-secret.json", fake_pull_secret() + "\n")
    assert_blocked_by(scan(repo, "--staged"), "pull-secret")


@pytest.mark.parametrize("depth", [1, 2], ids=["escaped once", "escaped twice"])
def test_a_pull_secret_inside_a_json_string_is_blocked(repo, depth):
    # The assisted-service API carries the pull secret as a JSON *string*, so request bodies and
    # examples hold it escaped: "pull_secret": "{\"auths\": {... \"auth\": \"...\"}}". A recorded
    # response that stores such a body as a string again escapes it twice: \\\"auth\\\".
    text = fake_pull_secret()
    for _ in range(depth):
        text = json.dumps({"pull_secret": text})
    stage(repo, "request.json", text + "\n")
    assert_blocked_by(scan(repo, "--staged"), "pull-secret")


def test_changing_only_the_auth_line_of_a_saved_pull_secret_is_blocked(repo):
    # gitleaks runs a rule only if one of its keywords is in the changed lines. Here the change is
    # just the `auth` line; the `auths` line above it is unchanged.
    commit(repo, "pull-secret.json", fake_pull_secret(indent=2) + "\n")
    old_auth = next(l for l in (repo / "pull-secret.json").read_text().splitlines() if '"auth":' in l)
    new_auth = next(l for l in fake_pull_secret(indent=2).splitlines() if '"auth":' in l)
    (repo / "pull-secret.json").write_text((repo / "pull-secret.json").read_text().replace(old_auth, new_auth))
    git(repo, "add", "pull-secret.json")
    assert_blocked_by(scan(repo, "--staged"), "pull-secret")


# What passes

def test_a_change_with_no_secrets_passes(repo):
    # How the collection is meant to be used: the token comes from the environment, never the file.
    stage(repo, "playbook.yml", "offline_token: \"{{ lookup('env', 'OFFLINE_TOKEN') }}\"\n")
    assert_passes(scan(repo, "--staged"))


def test_a_line_marked_gitleaks_allow_passes(repo):
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}  # gitleaks:allow\n")
    assert_passes(scan(repo, "--staged"))


def test_this_repositorys_own_history_passes():
    # The test plan's "CI scan passes on the current history"; it also catches rules that flag our
    # own files (these tests, CONTRIBUTING's Secrets section) and git refusing to read /work.
    assert_passes(scan(ROOT))


# The staged scan reads what will be committed

def test_a_staged_token_is_blocked_even_if_the_file_was_cleaned_afterwards(repo):
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    (repo / "vars.yml").write_text("offline_token: \"{{ lookup('env', 'OFFLINE_TOKEN') }}\"\n")
    assert_blocked_by(scan(repo, "--staged"), "offline-token")


def test_an_unstaged_token_does_not_block_a_clean_commit(repo):
    stage(repo, "playbook.yml", "name: clean\n")
    (repo / "vars.yml").write_text(f"offline_token: {fake_offline_token()}\n")  # never staged
    assert_passes(scan(repo, "--staged"))


def test_a_staged_token_is_blocked_in_a_repository_with_earlier_commits(repo):
    commit(repo, "playbook.yml", "name: clean\n")
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert_blocked_by(scan(repo, "--staged"), "offline-token")


# The staged scan reads files git treats as binary (issue #34). git shows no contents for them, so a
# scan of its diff would find nothing. Each way below makes git treat a file as binary; the setup
# returns the file to put the token in. The token is on line 2, to check the report points at it.

def attributes(path, line):
    def setup(repo):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(line + "\n")
        if not path.startswith(".git/"):
            git(repo, "add", path)
    return setup


def binary_driver(repo):
    attributes(".gitattributes", "*.dat diff=raw")(repo)
    git(repo, "config", "diff.raw.binary", "true")


def big_file_threshold(repo):
    # git treats every file above this size as binary; the default is 512 MiB.
    git(repo, "config", "core.bigFileThreshold", "10")


BINARY = {
    "marked binary": (attributes(".gitattributes", "*.env binary"), "creds.env"),
    "marked -diff": (attributes(".gitattributes", "*.dat -diff"), "creds.dat"),
    "a diff driver marked binary": (binary_driver, "creds.dat"),
    "marked in a subfolder": (attributes("sub/.gitattributes", "*.env binary"), "sub/creds.env"),
    "marked in .git/info/attributes": (attributes(".git/info/attributes", "*.env binary"), "creds.env"),
    "above core.bigFileThreshold": (big_file_threshold, "creds.yml"),
    "a nul byte": (lambda repo: None, "notes.txt"),
}


def binary_text(token_line, nul=True):
    return ("first line \x00\n" if nul else "first line\n") + token_line


def git_out(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, env=GIT_ENV, capture_output=True, text=True,
                          check=True).stdout


def assert_git_treats_as_binary(repo, name):
    # numstat shows "-" for the lines added and removed in a file git treats as binary.
    numstat = git_out(repo, "diff", "--cached", "--numstat", "--", name)
    assert numstat.startswith("-\t-\t"), numstat


def assert_reported_at(result, name, line):
    # Each fake token is also a JWT, so gitleaks' `jwt` rule reports it too: check the one record.
    records = result.output.split("\n\n")
    assert any(re.search(r"^RuleID:\s+offline-token$", r, re.M)
               and re.search(rf"^File:\s+{re.escape(name)}$", r, re.M)
               and re.search(rf"^Line:\s+{line}$", r, re.M) for r in records), result.output


@pytest.mark.parametrize("how", BINARY)
def test_a_staged_token_in_a_file_git_treats_as_binary_is_blocked(repo, how):
    make_binary, name = BINARY[how]
    make_binary(repo)
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    # Only "a nul byte" has one, so each other case is binary because of its own setting.
    stage(repo, name, binary_text(f"offline_token: {fake_offline_token()}\n", nul=how == "a nul byte"))
    assert_git_treats_as_binary(repo, name)
    result = scan(repo, "--staged")
    assert_blocked_by(result, "offline-token")
    assert_reported_at(result, name, 2)


def test_a_token_added_to_a_committed_binary_file_is_reported_at_its_line(repo):
    commit(repo, "notes.txt", "first line \x00\nsecond line\n")
    stage(repo, "notes.txt", f"first line \x00\nsecond line\noffline_token: {fake_offline_token()}\n")
    result = scan(repo, "--staged")
    assert_blocked_by(result, "offline-token")
    assert_reported_at(result, "notes.txt", 3)


@pytest.mark.parametrize("change", ["another line", "the executable bit"])
def test_a_clean_change_to_a_binary_file_holding_a_committed_token_is_not_blocked(repo, change):
    # Only what the commit adds is scanned, in binary files as in text ones.
    text = binary_text(f"offline_token: {fake_offline_token()}\n")
    commit(repo, "notes.txt", text)
    if change == "another line":
        stage(repo, "notes.txt", text + "third line\n")
    else:
        git(repo, "update-index", "--chmod=+x", "notes.txt")
    assert_passes(scan(repo, "--staged"))


def test_a_staged_binary_file_is_blocked_in_a_repository_with_earlier_commits(repo):
    commit(repo, "playbook.yml", "name: clean\n")
    stage(repo, "notes.txt", binary_text(f"offline_token: {fake_offline_token()}\n"))
    assert_blocked_by(scan(repo, "--staged"), "offline-token")


def test_a_staged_binary_file_is_blocked_even_if_it_was_cleaned_afterwards(repo):
    stage(repo, "notes.txt", binary_text(f"offline_token: {fake_offline_token()}\n"))
    (repo / "notes.txt").write_text("first line \x00\nclean\n")
    assert_blocked_by(scan(repo, "--staged"), "offline-token")


def test_an_unstaged_binary_file_does_not_block_a_clean_commit(repo):
    stage(repo, "playbook.yml", "name: clean\n")
    (repo / "notes.txt").write_text(binary_text(f"offline_token: {fake_offline_token()}\n"))  # never staged
    assert_passes(scan(repo, "--staged"))


def test_the_staged_scan_reads_the_index_git_names(repo, tmp_path):
    # `git commit -a` and `git commit <file>` stage into a temporary index and name it in
    # GIT_INDEX_FILE; .git/index holds only the clean file here.
    stage(repo, "playbook.yml", "name: clean\n")
    index = tmp_path / "other-index"
    (repo / "notes.txt").write_text(binary_text(f"offline_token: {fake_offline_token()}\n"))
    git(repo, "add", "notes.txt", env={**GIT_ENV, "GIT_INDEX_FILE": str(index)})
    (repo / "notes.txt").unlink()
    assert_passes(scan(repo, "--staged"))
    assert_blocked_by(scan(repo, "--staged", env={"GIT_INDEX_FILE": str(index)}), "offline-token")


# On a Mac, the container sees the checkout through a file share that can hand it the copy of a file from
# a few seconds before (issue #46). So the pre-commit hook sends the index on standard input
# (--stdin-index) with git's hash of it (--index-hash), and names the last commit (--head, or `none`
# before the first one).

def hash_of(repo, data):
    """git's hash of `data` (bytes), in the repository's format, as the hook computes it for the index."""
    return subprocess.run(["git", "hash-object", "--stdin"], cwd=repo, env=GIT_ENV, input=data,
                          capture_output=True, check=True).stdout.decode().strip()


def scan_with_index(repo, index, *flags, sent_hash=None):
    """A staged scan that reads `index` (bytes) on standard input, with its hash as the hook sends it,
    or `sent_hash` in its place (False for none)."""
    if sent_hash is None:
        sent_hash = hash_of(repo, index)
    hash_flags = ["--index-hash", sent_hash] if sent_hash else []
    result = subprocess.run([str(SCAN), "--staged", "--stdin-index", *hash_flags, *flags, str(repo)],
                            env=GIT_ENV, input=index, capture_output=True)
    result.output = (result.stdout + result.stderr).decode(errors="replace")
    return result


def index_with(repo, tmp_path, name, text):
    """An index with `name` staged on top of .git/index, which stays as it is; returns its bytes."""
    index = tmp_path / "next-index"
    if (repo / ".git" / "index").exists():
        index.write_bytes((repo / ".git" / "index").read_bytes())
    (repo / name).write_text(text)
    git(repo, "add", name, env={**GIT_ENV, "GIT_INDEX_FILE": str(index)})
    return index.read_bytes()


@pytest.fixture(params=["sha1", "sha256"])
def any_repo(tmp_path, request):
    """A repository with either hash: a SHA-256 index ends in a longer checksum, and its entries are longer."""
    git(tmp_path, "init", "-q", "-b", "main", f"--object-format={request.param}")
    return tmp_path


def hash_size(repo):
    return {"sha1": 20, "sha256": 32}[git_out(repo, "rev-parse", "--show-object-format").strip()]


def test_the_staged_scan_reads_the_index_on_standard_input(any_repo, tmp_path):
    repo = any_repo
    stage(repo, "playbook.yml", "name: clean\n")
    sent = index_with(repo, tmp_path, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert_passes(scan(repo, "--staged"))  # .git/index holds only the clean file
    assert_blocked_by(scan_with_index(repo, sent), "offline-token")


def test_the_staged_scan_on_standard_input_ignores_the_index_in_the_checkout(repo, tmp_path):
    # Here .git/index is the stale one, with a token the commit no longer has.
    sent = index_with(repo, tmp_path, "playbook.yml", "name: clean\n")
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert_passes(scan_with_index(repo, sent))


def broken_index(repo):
    return b"not an index\n"


def cut_short(repo):
    # git reads a cut-short index as the entries before the cut: an error message, but exit 0.
    whole = (repo / ".git" / "index").read_bytes()
    return whole[:len(whole) // 2]


def a_changed_byte(repo):
    # The first letter of the first file's name, after the 12-byte header and the entry's fixed part
    # (40 bytes, the object ID, 2 of flags): git reads the index without checking its checksum, so it
    # would scan another file name.
    whole = bytearray((repo / ".git" / "index").read_bytes())
    whole[12 + 40 + hash_size(repo) + 2] ^= 1
    return bytes(whole)


@pytest.mark.parametrize("make_index", [lambda repo: b"", broken_index, cut_short, a_changed_byte],
                         ids=["empty", "not an index", "cut short", "a changed byte"])
def test_a_staged_scan_with_a_bad_index_on_standard_input_cannot_run(any_repo, make_index):
    # Its hash matches here, as if the host's own index were bad: the scan's own checks must catch it.
    # .git/index holds a token too, so reading it instead would block (exit 1), not "cannot run".
    repo = any_repo
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    result = scan_with_index(repo, make_index(repo))
    assert_cannot_run(result)
    assert "standard input" in result.output, result.output


def cut_short_where_it_ends_in_zeros(repo, setting):
    """The whole index, with a token in its last file, and the index cut short inside a run of zeros.

    With index.skipHash, git writes zeros in place of the checksum. An index cut short inside a run of
    zeros (an entry with no file times, as `update-index --cacheinfo` or a merge writes) ends the same
    way, but its last file, the one with the token here, is gone. Where a setting says the checksum is
    blank, only git's message while it reads the index gives the cut away."""
    if setting:
        git(repo, "config", setting, "true")
    commit(repo, "README", "base\n")
    (repo / "token.txt").write_text(f"offline_token: {fake_offline_token()}\n")
    blob = git_out(repo, "hash-object", "-w", "token.txt").strip()
    (repo / "token.txt").unlink()
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},zz_token.yml")
    whole = (repo / ".git" / "index").read_bytes()
    n = hash_size(repo)
    # A cut inside the token's own entry: one further on (feature.manyFiles adds an extension after the
    # entries) leaves every file whole, and the token is found. Where no run of zeros there is long
    # enough, the zeros are added. git may notice only later, while gitleaks reads the changes; either
    # way, the scan can't run.
    end = whole.index(b"zz_token.yml")
    cuts = [k for k in range(13 + n, end) if whole[k - n:k] == bytes(n)]
    return whole, whole[:max(cuts)] if cuts else whole[:end] + bytes(n)


@pytest.mark.parametrize("setting", [None, "index.skipHash", "feature.manyFiles"])
def test_a_staged_scan_with_an_index_cut_short_where_it_ends_in_zeros_cannot_run(any_repo, setting):
    repo = any_repo
    whole, sent = cut_short_where_it_ends_in_zeros(repo, setting)
    result = scan_with_index(repo, sent, sent_hash=hash_of(repo, whole))
    assert_cannot_run(result)
    assert "standard input" in result.output, result.output


@pytest.mark.parametrize("setting, why", [
    (None, "is damaged or cut short"),  # the checksum
    ("index.skipHash", "can't read the staged files"),  # git's message while it reads the index
    # git crashes (SHA-1), or reads it and gitleaks reports git's error (SHA-256): no reason to check.
    ("feature.manyFiles", None),
])
def test_a_staged_scan_by_hand_of_an_index_cut_short_where_it_ends_in_zeros_cannot_run(any_repo, setting, why):
    # By hand there is no hash to check (issue #48).
    repo = any_repo
    _, cut = cut_short_where_it_ends_in_zeros(repo, setting)
    (repo / ".git" / "index").write_bytes(cut)
    result = scan(repo, "--staged")
    assert_cannot_run(result)
    if why:
        assert why in result.output, result.output


def zeros_from_inside_the_last_entry(whole, n):
    # From the second byte of the last file's object ID: git then reads an entry with no name and a
    # made-up ID, drops it from the tree and says nothing (the review of the fix found this).
    name = whole.rindex(b"token.txt")
    return whole[:name - 2 - n + 1] + bytes(n)


def a_changed_letter(whole, n):
    # The first letter of the first file's name, as in a_changed_byte above.
    changed = bytearray(whole)
    changed[12 + 40 + n + 2] ^= 1
    return bytes(changed)


INDEX_DAMAGE = {"zeros from inside the last entry": zeros_from_inside_the_last_entry,
                "cut short": lambda whole, n: whole[:len(whole) // 2],
                "a changed byte": a_changed_letter}


@pytest.mark.parametrize("damage", INDEX_DAMAGE)
def test_a_staged_scan_whose_index_doesnt_match_the_hash_it_was_given_cannot_run(any_repo, tmp_path, damage):
    # Whatever happens to the index between the hook and the scan, the hash shows it. With index.skipHash
    # there is no checksum to check, and git may read a damaged index without a word.
    repo = any_repo
    git(repo, "config", "index.skipHash", "true")
    commit(repo, "README", "base\n")
    whole = index_with(repo, tmp_path, "token.txt", f"offline_token: {fake_offline_token()}\n")
    sent = INDEX_DAMAGE[damage](whole, hash_size(repo))
    result = scan_with_index(repo, sent, "--head", git_out(repo, "rev-parse", "HEAD").strip(),
                             sent_hash=hash_of(repo, whole))
    assert_cannot_run(result)
    # The hash check, not the checksum, which a cut-short index fails too.
    assert "standard input" in result.output and "hash" in result.output, result.output


def test_a_staged_scan_given_an_index_hash_without_standard_input_cannot_run(repo):
    # The hash is of the index on standard input; ignored, a wrong one would go unnoticed.
    stage(repo, "playbook.yml", "name: clean\n")
    result = scan(repo, "--staged", "--index-hash", "0" * 40)
    assert_cannot_run(result)
    assert "standard input" in result.output, result.output


@pytest.mark.parametrize("given", ["no hash", "a shortened hash"])
def test_a_staged_scan_on_standard_input_without_the_whole_hash_of_what_was_sent_cannot_run(repo, tmp_path, given):
    commit(repo, "README", "base\n")
    sent = index_with(repo, tmp_path, "playbook.yml", "name: clean\n")
    result = scan_with_index(repo, sent, sent_hash=False if given == "no hash" else hash_of(repo, sent)[:12])
    assert_cannot_run(result)
    assert "standard input" in result.output, result.output


@pytest.mark.parametrize("setting", ["index.skipHash", "feature.manyFiles"])
@pytest.mark.parametrize("staged", ["a token", "a clean file"])
@pytest.mark.parametrize("how", ["standard input", "by hand"])
def test_the_staged_scan_reads_an_index_without_a_checksum(any_repo, tmp_path, setting, staged, how):
    # Both settings make git write zeros in place of the index's checksum: nothing to check, but the
    # scan must still read it, rather than block every commit. By hand, it reads .git/index, and only
    # the repository's config can say the checksum was left blank.
    repo = any_repo
    git(repo, "config", setting, "true")
    commit(repo, "README", "base\n")
    text = f"offline_token: {fake_offline_token()}\n" if staged == "a token" else "name: clean\n"
    if how == "standard input":
        sent = index_with(repo, tmp_path, "vars.yml", text)
        result = scan_with_index(repo, sent, "--head", git_out(repo, "rev-parse", "HEAD").strip())
    else:
        stage(repo, "vars.yml", text)
        sent = (repo / ".git" / "index").read_bytes()
        result = scan(repo, "--staged")
    assert sent[-hash_size(repo):] == bytes(hash_size(repo)), "git wrote a checksum after all"
    if staged == "a token":
        assert_blocked_by(result, "offline-token")
    else:
        assert_passes(result)


@pytest.mark.parametrize("value", ["yes", "1", "on"])
def test_the_staged_scan_by_hand_reads_an_index_without_a_checksum_whatever_true_is_written_as(repo, value):
    git(repo, "config", "index.skipHash", value)
    commit(repo, "README", "base\n")
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert_blocked_by(scan(repo, "--staged"), "offline-token")


def test_index_skiphash_false_overrides_feature_manyfiles_by_hand(repo):
    # git then writes a checksum, so an index whose checksum is zeros is damaged.
    git(repo, "config", "feature.manyFiles", "true")
    git(repo, "config", "index.skipHash", "false")
    commit(repo, "README", "base\n")
    stage(repo, "playbook.yml", "name: clean\n")
    index = repo / ".git" / "index"
    n = hash_size(repo)
    assert index.read_bytes()[-n:] != bytes(n), "git left the checksum blank after all"
    index.write_bytes(index.read_bytes()[:-n] + bytes(n))
    result = scan(repo, "--staged")
    assert_cannot_run(result)
    assert "damaged" in result.output, result.output


def test_the_staged_scan_reads_an_index_without_a_checksum_set_outside_the_repository(repo, tmp_path):
    # The repository's own config says nothing: the setting was in the user's config, given with
    # `git -c`, or turned off since git wrote the index. The hash shows the index is what the hook read.
    commit(repo, "README", "base\n")
    index = tmp_path / "next-index"
    index.write_bytes((repo / ".git" / "index").read_bytes())
    (repo / "vars.yml").write_text(f"offline_token: {fake_offline_token()}\n")
    git(repo, "-c", "index.skipHash=true", "add", "vars.yml", env={**GIT_ENV, "GIT_INDEX_FILE": str(index)})
    sent = index.read_bytes()
    assert sent[-hash_size(repo):] == bytes(hash_size(repo)), "git wrote a checksum after all"
    assert_blocked_by(scan_with_index(repo, sent), "offline-token")


def test_the_staged_scan_compares_with_the_last_commit_it_is_given(repo, tmp_path):
    # The container's view of the branch is a commit older than the real last one. Compared with that
    # older one, a token it held, removed since and now brought back, would look unchanged.
    token_line = f"offline_token: {fake_offline_token()}\n"
    commit(repo, "vars.yml", token_line)
    older = git_out(repo, "rev-parse", "HEAD").strip()
    commit(repo, "vars.yml", "name: clean\n")
    last = git_out(repo, "rev-parse", "HEAD").strip()
    sent = index_with(repo, tmp_path, "vars.yml", token_line)
    git(repo, "update-ref", "refs/heads/main", older)
    assert_blocked_by(scan_with_index(repo, sent, "--head", last), "offline-token")


def test_the_staged_scan_given_no_last_commit_reads_every_staged_file(repo, tmp_path):
    # The first commit on a new (orphan) branch, while the container still sees the old branch, which
    # already holds the token.
    commit(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    sent = index_with(repo, tmp_path, "playbook.yml", "name: clean\n")
    assert_blocked_by(scan_with_index(repo, sent, "--head", "none"), "offline-token")


@pytest.mark.parametrize("head", ["a commit it doesn't have", "a branch name", "a tree",
                                  "a shortened commit ID"])
def test_a_staged_scan_given_a_last_commit_it_cant_use_cannot_run(repo, tmp_path, head):
    # Only a full commit ID names one commit for sure; a name is looked up in the container's view.
    commit(repo, "README", "base\n")
    sent = index_with(repo, tmp_path, "playbook.yml", "name: clean\n")
    value = {"a commit it doesn't have": "1" * 40, "a branch name": "main",
             "a tree": git_out(repo, "rev-parse", "HEAD^{tree}").strip(),
             "a shortened commit ID": git_out(repo, "rev-parse", "--short=12", "HEAD").strip()}[head]
    result = scan_with_index(repo, sent, "--head", value)
    assert_cannot_run(result)
    assert "last commit" in result.output, result.output


# Settings in the repository that would hide a file's contents from the scan. Each setup gets the
# repository before the token's file is added, and returns the file to put it in.

def textconv_driver(repo):
    # A textconv driver turns a file into text for diffs, and can show anything, or nothing.
    attributes(".gitattributes", "*.cfg diff=hide")(repo)
    git(repo, "config", "diff.hide.textconv", "true")  # `true` prints nothing
    return "creds.cfg"


def color_always(repo):
    git(repo, "config", "color.ui", "always")
    return "vars.yml"


def no_root_diff(repo):
    # git log shows no changes for a first commit with this setting; here the token is in the first one.
    git(repo, "config", "log.showRoot", "false")
    return "vars.yml"


HIDING_SETTINGS = {"a textconv driver": textconv_driver, "color.ui=always": color_always,
                   "log.showRoot=false": no_root_diff}


@pytest.mark.parametrize("setting", HIDING_SETTINGS)
@pytest.mark.parametrize("mode", ["staged", "full"])
def test_a_setting_that_hides_contents_from_git_doesnt_hide_a_token(repo, mode, setting):
    name = HIDING_SETTINGS[setting](repo)
    if mode == "staged":
        stage(repo, name, f"offline_token: {fake_offline_token()}\n")
    else:
        commit(repo, name, f"offline_token: {fake_offline_token()}\n")
    assert_blocked_by(scan_in(repo, mode), "offline-token")


def test_a_replace_ref_on_head_doesnt_hide_a_staged_token(repo):
    # `git replace` swaps a commit for another wherever git reads it. Here HEAD's stand-in already
    # holds the staged token, so a diff against "HEAD" would show nothing new.
    commit(repo, "playbook.yml", "name: clean\n")
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    stand_in = git_out(repo, "commit-tree", "-m", "stand-in", git_out(repo, "write-tree").strip()).strip()
    git(repo, "replace", "HEAD", stand_in)
    assert_blocked_by(scan(repo, "--staged"), "offline-token")


# The staged scan reads only what the commit adds, not what's already committed

@pytest.mark.parametrize("name, text", [("vars.yml", "offline_token: {token}\n"),
                                        ("notes.txt", "first line \x00\noffline_token: {token}\n")],
                         ids=["text file", "binary file"])
@pytest.mark.parametrize("change", ["delete", "rename"])
def test_deleting_or_renaming_a_committed_token_is_not_blocked(repo, name, text, change):
    # Such a commit adds no secret; CI's full scan still finds the one already in the history.
    commit(repo, name, text.format(token=fake_offline_token()))
    if change == "delete":
        git(repo, "rm", "-q", name)
    else:
        git(repo, "mv", name, "moved-" + name)
    assert_passes(scan(repo, "--staged"))


def test_a_clean_change_after_a_committed_token_is_not_blocked(repo):
    commit(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    stage(repo, "playbook.yml", "name: clean\n")
    assert_passes(scan(repo, "--staged"))


@pytest.mark.parametrize("history", ["no commits", "a committed token"])
def test_a_staged_scan_with_nothing_staged_passes(repo, history):
    if history == "a committed token":
        commit(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert_passes(scan(repo, "--staged"))


# The staged scan writes nothing into the repository, which is mounted read-only in the container
# (the test repositories here are writable, so a write wouldn't fail), and leaves nothing behind.

STAGED_OUTCOMES = {
    "passes": lambda repo: stage(repo, "playbook.yml", "name: clean\n"),
    "blocks": lambda repo: stage(repo, "notes.txt", binary_text(f"offline_token: {fake_offline_token()}\n")),
    # Something staged, so git reads the attributes, and complains (see GIT_PROBLEMS below).
    "cannot run": lambda repo: (stage(repo, "playbook.yml", "name: clean\n"),
                                (repo / ".gitattributes").write_text("*.yml -!x\n")),
}


def files_under(folder):
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))


def contents_under(folder):
    # Contents too, so a file changed in place (the index, the config) is caught as well.
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("outcome", STAGED_OUTCOMES)
def test_the_staged_scan_writes_nothing_into_the_repository(repo, outcome):
    commit(repo, "README", "base\n")
    STAGED_OUTCOMES[outcome](repo)
    before = files_under(repo / ".git"), contents_under(repo / ".git")
    scan(repo, "--staged")
    assert (files_under(repo / ".git"), contents_under(repo / ".git")) == before


@pytest.mark.parametrize("outcome", STAGED_OUTCOMES)
def test_the_staged_scan_leaves_no_temporary_files(repo, tmp_path, outcome):
    commit(repo, "README", "base\n")
    STAGED_OUTCOMES[outcome](repo)
    temp = tmp_path / "temp"
    temp.mkdir()
    scan(repo, "--staged", env={"TMPDIR": str(temp)})
    assert files_under(temp) == []


def test_the_staged_scan_needs_no_git_identity(repo):
    # The hook's container has no git user name or email (HOME is elsewhere), and the commit's own
    # author is none of the scan's business.
    stage(repo, "notes.txt", binary_text(f"offline_token: {fake_offline_token()}\n"))
    env = {"HOME": "/nonexistent", "PATH": GIT_ENV["PATH"]}
    result = subprocess.run([str(SCAN), "--staged", str(repo)], env=env, capture_output=True, text=True)
    result.output = result.stdout + result.stderr
    assert_blocked_by(result, "offline-token")


def read_only(folder):
    """Makes every folder under `folder` read-only, like the container's mount; returns an undo."""
    folders = [folder, *(p for p in folder.rglob("*") if p.is_dir())]
    for f in folders:
        f.chmod(0o555)
    return lambda: [f.chmod(0o755) for f in folders]


@pytest.mark.parametrize("outcome", STAGED_OUTCOMES)
def test_the_staged_scan_on_standard_input_writes_nothing_and_leaves_nothing(repo, tmp_path_factory, outcome):
    commit(repo, "README", "base\n")
    STAGED_OUTCOMES[outcome](repo)
    sent = (repo / ".git" / "index").read_bytes()
    sent_hash = hash_of(repo, sent)
    temp = tmp_path_factory.mktemp("temp")  # outside the repository, which turns read-only
    before = files_under(repo / ".git"), contents_under(repo / ".git")
    undo = read_only(repo)  # a file written and removed again would leave no trace (root ignores this)
    try:
        result = subprocess.run([str(SCAN), "--staged", "--stdin-index", "--index-hash", sent_hash,
                                 "--head", git_out(repo, "rev-parse", "HEAD").strip(), str(repo)],
                                env={**GIT_ENV, "TMPDIR": str(temp)}, input=sent, capture_output=True)
    finally:
        undo()
    output = (result.stdout + result.stderr).decode(errors="replace")
    assert result.returncode == {"passes": 0, "blocks": 1, "cannot run": 2}[outcome], output
    assert (files_under(repo / ".git"), contents_under(repo / ".git")) == before
    assert files_under(temp) == []


# The scan refuses to say "no leaks" when it couldn't read anything

def assert_cannot_run(result):
    # Exactly 2: a scan that found a token and then hit a problem would exit 1 even without the check.
    assert result.returncode == 2, result.output
    assert "scan cannot run" in result.output, result.output


@pytest.mark.parametrize("flags", [("--staged",), ()], ids=["staged", "full"])
def test_a_folder_that_is_not_a_git_repository_cannot_be_scanned(tmp_path, flags):
    (tmp_path / "vars.yml").write_text("name: clean\n")
    assert_cannot_run(scan(tmp_path, *flags))


@pytest.mark.parametrize("flags", [("--staged",), ()], ids=["staged", "full"])
def test_a_repository_whose_git_folder_is_out_of_reach_cannot_be_scanned(tmp_path, flags):
    # A git worktree's .git is a file pointing elsewhere; in the container, that place isn't mounted.
    (tmp_path / ".git").write_text("gitdir: /nonexistent/.git/worktrees/wt\n")
    assert_cannot_run(scan(tmp_path, *flags))


def test_a_staged_scan_with_a_missing_index_file_cannot_run(repo):
    # git treats a missing index as "everything deleted" and shows nothing added, so a scan would pass.
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert_cannot_run(scan(repo, "--staged", env={"GIT_INDEX_FILE": "/nonexistent/index"}))


def test_a_staged_scan_whose_index_names_a_missing_file_cannot_run(repo):
    # An index entry whose contents git doesn't have, so nothing can be read (or written) from it.
    stage(repo, "playbook.yml", "name: clean\n")
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{'1' * 40},vars.yml")
    assert_cannot_run(scan(repo, "--staged"))


# gitleaks reads the changes from a git command it runs itself. If git writes anything to its error
# output, apart from a few notices gitleaks knows are harmless, gitleaks stops reading, logs an error,
# says "no leaks found" and exits 0 (issue #42). Each problem below makes git complain on every command;
# the scan must say it cannot run, and pass on git's message so the user knows what to fix.

def unreadable_gitattributes(repo):
    # root can read any file, so this only works as another user; the dev container runs as `dev`.
    if os.geteuid() == 0:
        pytest.skip("root ignores file permissions")
    (repo / ".gitattributes").write_text("*.yml text\n")
    (repo / ".gitattributes").chmod(0)


GIT_PROBLEMS = {
    "invalid attribute name": (lambda repo: (repo / ".gitattributes").write_text("*.yml -!x\n"),
                               "is not a valid attribute name"),
    "negative attribute pattern": (lambda repo: (repo / ".gitattributes").write_text("!*.yml text\n"),
                                   "Negative patterns are ignored"),
    "bad info/attributes": (lambda repo: (repo / ".git" / "info" / "attributes").write_text("*.yml -!x\n"),
                            "is not a valid attribute name"),
    "unreadable .gitattributes": (unreadable_gitattributes, "unable to access"),
    "bad config value": (lambda repo: git(repo, "config", "diff.renames", "maybe"), "bad boolean config value"),
    "broken alternates": (lambda repo: (repo / ".git" / "objects" / "info" / "alternates").write_text("/nonexistent/objects\n"),
                          "alternate object path"),
}


def scan_in(repo, mode):
    return scan(repo, *(["--staged"] if mode == "staged" else []))


@pytest.mark.parametrize("problem", GIT_PROBLEMS)
@pytest.mark.parametrize("mode", ["staged", "full"])
def test_a_scan_during_which_git_reports_a_problem_cannot_run(repo, mode, problem):
    token_line = f"offline_token: {fake_offline_token()}\n"
    if mode == "staged":
        stage(repo, "vars.yml", token_line)
    else:
        commit(repo, "vars.yml", token_line)
    make_problem, message = GIT_PROBLEMS[problem]
    make_problem(repo)
    result = scan_in(repo, mode)
    assert_cannot_run(result)
    assert message in result.output, result.output


def test_a_full_scan_of_a_history_with_a_missing_object_cannot_run(repo):
    # git stops partway through the history: every commit after the missing object goes unread.
    commit(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    blob = subprocess.run(["git", "rev-parse", "HEAD:vars.yml"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    result = scan(repo)
    assert_cannot_run(result)
    assert "unable to read" in result.output, result.output


def test_a_scan_that_may_have_found_a_token_before_a_problem_cannot_run(repo):
    # git log shows the newest commit, with the token, then dies on an older one. gitleaks reads git's
    # output and its errors side by side, so whether it found the token first is down to timing. Either
    # way the scan must say it cannot run: "leaks found" would hide that the rest went unread.
    commit(repo, "notes.txt", "older notes\n")
    blob = subprocess.run(["git", "rev-parse", "HEAD:notes.txt"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    commit(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    assert_cannot_run(scan(repo))


# The scan also needs proof that gitleaks finished: its closing "no leaks found" or "leaks found" line.
# Without it, exit 0 proves nothing. With a full /tmp, for example, gitleaks' log can't be written, so
# no ERR line can be seen either, and the scan used to pass in silence. Each fake below stands in for
# gitleaks, first on the PATH.
FAKE_GITLEAKS = {
    "ends without a word": "exit 0",
    "is killed": "kill -9 $$",
    "fails with a fatal error": 'echo "4:00AM FTL unable to load gitleaks config" >&2; exit 1',
    # What gitleaks says when it stopped early: "no leaks found" is in it, but isn't the closing line.
    "reports a partial scan": 'echo "4:00AM WRN no leaks found in partial scan" >&2; exit 0',
    # The closing line is there, but no exit status gitleaks gives for a finished scan.
    "exits with an unknown status": 'echo "4:00AM INF no leaks found" >&2; exit 3',
}


@pytest.mark.parametrize("fake", FAKE_GITLEAKS)
def test_a_scan_with_no_proof_that_gitleaks_finished_cannot_run(repo, tmp_path, fake):
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    (bin_dir / "gitleaks").write_text(f"#!/bin/sh\n{FAKE_GITLEAKS[fake]}\n")
    (bin_dir / "gitleaks").chmod(0o755)
    assert_cannot_run(scan(repo, "--staged", env={"PATH": f"{bin_dir}:{GIT_ENV['PATH']}"}))


def test_a_scan_without_gitleaks_cannot_run(repo):
    # gitleaks is in /usr/local/bin in the dev container; git, sh and the rest are in /usr/bin and /bin.
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    assert_cannot_run(scan(repo, "--staged", env={"PATH": "/usr/bin:/bin"}))


@pytest.mark.parametrize("mode", ["staged", "full"])
def test_a_notice_gitleaks_knows_is_harmless_does_not_stop_the_scan(repo, mode):
    # With more renames than diff.renameLimit, git says rename detection was skipped and shows each
    # rename as a deletion and an addition, so nothing goes unread. gitleaks logs it as a warning.
    for i in range(3):
        commit(repo, f"notes{i}.txt", f"notes number {i}, long enough to be matched as a rename\n")
    for i in range(3):
        git(repo, "mv", f"notes{i}.txt", f"moved{i}.txt")
        (repo / f"moved{i}.txt").write_text(f"notes number {i}, long enough to be matched as a rename\nmore\n")
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    git(repo, "add", "-A")
    if mode == "full":
        git(repo, "commit", "-q", "--no-verify", "-m", "move notes")
    git(repo, "config", "diff.renameLimit", "1")
    result = scan_in(repo, mode)
    assert "rename detection was skipped" in result.output, result.output  # the notice did happen
    assert_blocked_by(result, "offline-token")


def test_a_broken_fsmonitor_setting_does_not_stop_the_staged_scan(repo):
    # core.fsmonitor speeds up reading the work tree, which a staged scan doesn't need. A hook the
    # container can't run (a host path, say) makes git complain, so the scan must not use it.
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    git(repo, "config", "core.fsmonitor", "/nonexistent/fsmonitor-hook")
    assert_blocked_by(scan(repo, "--staged"), "offline-token")


@pytest.mark.parametrize("url", ["my_alias:owner/repo", "someone@github.com:owner/repo"])
def test_a_remote_gitleaks_cant_parse_does_not_stop_the_full_scan(repo, url):
    # gitleaks reads the remote's URL to link findings to the code host, and logs an error when it
    # can't parse it, as for an ssh alias. That isn't a problem with reading the changes.
    commit(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    git(repo, "remote", "add", "origin", url)
    assert_blocked_by(scan(repo), "offline-token")


# The full scan reads every commit

def test_a_clean_history_passes_the_full_scan(repo):
    commit(repo, "playbook.yml", "name: clean\n")
    commit(repo, "vars.yml", "offline_token: \"{{ lookup('env', 'OFFLINE_TOKEN') }}\"\n")
    assert_passes(scan(repo))


def test_the_full_scan_finds_a_secret_removed_in_a_later_commit(repo):
    # Deleting a token doesn't unpublish it: CI scans every commit, not just the last one.
    commit(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    git(repo, "rm", "-q", "vars.yml")
    git(repo, "commit", "-q", "--no-verify", "-m", "remove token")
    assert_passes(scan(repo, "--staged"))  # nothing staged
    assert_blocked_by(scan(repo), "offline-token")


def test_the_full_scan_finds_a_secret_added_in_a_merge_commit(repo):
    # A merge commit's own changes (say, while resolving a conflict) aren't shown by a plain `git log -p`.
    commit(repo, "playbook.yml", "name: clean\n")
    git(repo, "switch", "-q", "-c", "topic")
    commit(repo, "topic.yml", "name: topic\n")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "topic")
    stage(repo, "vars.yml", f"offline_token: {fake_offline_token()}\n")
    git(repo, "commit", "-q", "--no-verify", "-m", "merge topic")
    assert_blocked_by(scan(repo), "offline-token")


@pytest.mark.parametrize("how", ["marked binary", "nul byte"])
def test_the_full_scan_reads_files_git_treats_as_binary(repo, how):
    # git shows no contents for a file it treats as binary, so a scan of its diff would find nothing.
    # Either .gitattributes says so, or git guesses it from a NUL byte.
    token_line = f"offline_token: {fake_offline_token()}\n"
    if how == "marked binary":
        commit(repo, ".gitattributes", "*.env binary\n")
        commit(repo, "creds.env", token_line)
    else:
        commit(repo, "notes.txt", "\x00" + token_line)
    assert_blocked_by(scan(repo), "offline-token")


# The report never shows the secret, in either mode (CI logs are public)

@pytest.mark.parametrize("mode", ["staged", "full"])
def test_the_report_never_prints_any_part_of_the_secret(repo, mode):
    token = fake_offline_token()
    if mode == "staged":
        stage(repo, "vars.yml", f"offline_token: {token}\n")
        result = scan(repo, "--staged")
    else:
        commit(repo, "vars.yml", f"offline_token: {token}\n")
        result = scan(repo)
    assert_blocked_by(result, "offline-token")
    for part in token.split("."):
        assert part not in result.output

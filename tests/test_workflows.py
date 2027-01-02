"""The workflows and the save-accounts action: the sweep's steps in a safe order (daily-sweep.yml, read as text: no
YAML parser here), and their shell run as the runner runs it, with a fake `gh` (the wait for a data PR, on-main.sh)."""

import os
import re
import shutil
import subprocess
from pathlib import Path

from pa_bailar import config

ROOT = Path(__file__).resolve().parent.parent
SWEEP = (ROOT / ".github" / "workflows" / "daily-sweep.yml").read_text(encoding="utf-8")


def step(name: str) -> int:
    """Where the step called `name` is in the workflow (it must be there, once). One the `stories` job repeats has its
    anchor on the line before (`- &name`)."""
    found = re.findall(rf"^(?:      - |        )name: {re.escape(name)}\n", SWEEP, re.MULTILINE)
    assert len(found) == 1, (name, found)
    return SWEEP.index(found[0])


def job(name: str) -> str:
    """A job's text."""
    text = SWEEP[SWEEP.index(f"\n  {name}:\n") + 1 :]
    following = re.search(r"\n  [a-z-]+:\n", text)
    return text[: following.start()] if following else text


def steps_of(text: str) -> list[str]:
    """A job's steps, each alias replaced by the step it repeats."""
    steps = re.split(r"\n      - ", text[text.index("\n    steps:\n") :])[1:]
    shared = {match[1]: one for one in re.split(r"\n      - ", SWEEP) if (match := re.match(r"&([a-z-]+)\n", one))}
    return [shared[one[1:].split("\n")[0]] if one.startswith("*") else one for one in steps]


def step_name(text: str) -> str:
    """A step's name, or the action or command of one without."""
    lines = [line.strip() for line in text.splitlines() if not line.startswith("&")]
    return lines[0].removeprefix("name: ")


def minutes(name: str) -> int:
    """A workflow-level setting in minutes (`env:` NAME: N)."""
    match = re.search(rf"^  {name}: (\d+)", SWEEP, re.MULTILINE)
    assert match, name
    return int(match.group(1))


def test_a_run_waits_for_an_open_data_pr_before_it_copies_the_site():
    """A run right after a scheduled sweep (an owner's request) used to check out the site and the images, then wait
    for that sweep's data PR: its copy lacked the PR's events, so it deleted their flyers from the images repository
    and opened a PR that conflicted with the first one for good (the bug-squash pass, 6 Oct 2026)."""
    wait = step("Make sure the last data PR merged")
    assert wait < step("Check out the site repository")
    assert wait < step("Check out the images repository")
    assert wait < step("Copy the images into the site's data")
    assert wait < step("Run the sweep")


def test_the_wait_lists_the_site_s_open_prs_without_a_search():
    """`gh pr list --label` is a search, and the workflow's token searches only its own repository: the wait saw no
    data PR, so sweeps ran on past five unmerged ones and their events never reached the site (10–17 Oct 2026)."""
    job = SWEEP[step("Make sure the last data PR merged") :]
    lines = job[: job.index("\n      - ", 1)].splitlines()
    wait = "\n".join(line for line in lines if not line.lstrip().startswith("#"))  # the commands, not the comments
    assert "gh pr list" not in wait and "search/" not in wait
    assert 'gh api "repos/$SITE_OWNER/$SITE_REPO/pulls?state=open' in wait


def test_the_steps_that_keep_progress_need_the_wait_to_have_passed():
    """When the wait for an earlier data PR fails, nothing was checked out: a step that runs unless cancelled (to keep
    a failed sweep's progress) would fail in turn on folders that aren't there (the review pass, 7 Oct)."""
    text = job("sweep")
    after_wait = text[text.index("name: Make sure the last data PR merged\n") :]
    assert "        id: wait\n" in after_wait
    conditions = re.findall(r"^        if: \$\{\{ !cancelled\(\)(.*)\}\}", after_wait, re.MULTILINE)
    assert conditions, "no step runs unless cancelled?"
    for condition in conditions:
        assert condition.startswith(" && steps.wait.outcome == 'success'"), condition


def limit(text: str, spaces: int) -> int:
    found = re.search(rf"^ {{{spaces}}}timeout-minutes: (\d+)", text, re.MULTILINE)
    assert found
    return int(found.group(1))


def test_the_sweep_job_has_room_for_its_longest_run():
    """A job timeout cancels the steps after it, the state's save among them: the job's limit must hold the wait for
    an earlier data PR, the sweep step, the wait for its own PR, and ~10 minutes for the rest (setup, the PR, the
    state). With the wait moved first (#136) the old 60 minutes didn't (the review pass, 6 Oct)."""
    text = job("sweep")
    sweep_step = limit(text[text.index("- name: Run the sweep\n") :], 8)
    assert sweep_step > config.MAX_RUN_MINUTES
    longest = minutes("OPEN_DATA_PR_WAIT_MINUTES") + sweep_step + minutes("MERGE_TIMEOUT_MINUTES") + 10
    assert limit(text, 4) >= longest, f"the job's {limit(text, 4)} minutes < the longest run's {longest}"


def test_the_stories_end_in_time_for_whoever_waits_for_the_run():
    """The reading ends by the clock (story_turns.reading_ends), from how long an owner's request waits: the same number
    as the admin workflow's, with what comes after the reading kept aside, and both limits past the longest reading."""
    admin = (ROOT / ".github" / "workflows" / "admin.yml").read_text(encoding="utf-8")
    assert re.findall(r"WAIT_MINUTES: (\d+)", admin) == [str(config.REQUEST_WAIT_MINUTES)]
    assert minutes("MERGE_TIMEOUT_MINUTES") + 10 <= config.STORIES_CLOSING_MINUTES
    text = job("stories")
    longest = config.REQUEST_WAIT_MINUTES - config.STORIES_CLOSING_MINUTES
    step_limit = limit(text[text.index("- name: Read the accounts' stories\n") :], 8)
    assert step_limit * 60 > longest * 60 + config.GEMINI_TIMEOUT_SECONDS  # its own budget ends first
    assert limit(text, 4) >= step_limit + config.STORIES_CLOSING_MINUTES


def test_the_stories_have_their_own_job_after_the_sweep_has_published():
    """Until 1 Jan 2027 they were a step of the sweep's: its events waited for them, in 20 minutes (31 Dec: 80 stories
    fetched and never looked at). In the same run, that cron-job.org starts: no other trigger to fail."""
    text = job("stories")
    assert "    needs: sweep\n" in text
    assert re.findall(r"^      (\w+): write", text, re.MULTILINE) == ["contents"]  # the state's branch, nothing else
    assert "!cancelled() && needs.sweep.outputs.stories == 'true'" in text  # even when the sweep failed partway
    order = [step_name(one) for one in steps_of(text)]
    for earlier, later in zip(
        (
            wanted := [
                "Make sure the last data PR merged",  # the sweep's own, if it's still open
                "Read the sweep state",
                "Check out the site repository",
                "Copy the images into the site's data",
                "Read the accounts' stories",
                "Write the status for the admin page",
                "Save the images to their repository",
                "Open a data pull request in the site repository if events changed",
                "Save the sweep state",
                "Wait for the data PR to merge",
            ]
        ),
        wanted[1:],
        strict=False,
    ):
        assert order.index(earlier) < order.index(later)
    reading = next(one for one in steps_of(text) if step_name(one) == "Read the accounts' stories")
    assert "continue-on-error: true" in reading  # its readers are outside Meta: never the run's failure
    night = job("sweep")[job("sweep").index("- name: See if it's a night for the stories\n") :]
    for given in ("issue", "post_url", "story", "hide"):  # not on the owner's requests
        assert f"inputs.{given} == ''" in night[: night.index("run: ")]
    # A data PR that wasn't opened: its stories stay unread too.
    assert re.search(r"for file in processed_posts\.json accounts\.json stories\.json; do", SWEEP)


def test_every_step_the_stories_repeat_finds_what_it_reads():
    """A repeated step reads other steps' results by their id: each must be a step of the `stories` job too."""
    steps = steps_of(job("stories"))
    ids = {match[1] for one in steps if (match := re.search(r"^        id: (\w+)", one, re.MULTILINE))}
    read = {name for one in steps for name in re.findall(r"steps\.(\w+)\.", one)}
    assert read and read <= ids, read - ids


def test_a_runs_two_data_prs_have_their_own_branch():
    """The sweep's and its stories': a push to the other's branch would be refused."""
    assert 'branch="data/${GITHUB_JOB}-${day}-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"' in SWEEP
    assert "name: site-data-${{ github.job }}-${{ github.run_id }}" in SWEEP


def test_no_workflow_pushes_to_main_accounts_go_through_the_bots_pr():
    """main's ruleset takes changes only through a pull request with `ci` (enforced since the backend went public, 6 Oct
    2026). Both workflows that add an account pushed accounts.txt to main, were refused, and every account added with
    the admin tools since then was lost (the admin inbox's /cuenta, 23 Oct). They save it through save-accounts now,
    whose PR the bot opens (one opened with the workflow's own token would start no `ci`, so it could never merge)."""
    workflows = ROOT / ".github" / "workflows"
    for workflow, save in (
        (workflows / "admin.yml", "Save the added account"),
        (workflows / "daily-sweep.yml", "Save an account added by hand"),
    ):
        text = workflow.read_text(encoding="utf-8")
        steps = re.split(r"\n      - (?:&[a-z-]+\n        )?(?=name: )", text)
        pushes_to_main = [s.split("\n")[0] for s in steps if re.search(r"git push\b[^\n]*\bmain\b", s)]
        # The images go to main of their own repository, which has no ruleset (backend ARCHITECTURE §10.2).
        assert set(pushes_to_main) <= {"name: Save the images to their repository"}, (workflow.name, pushes_to_main)
        step_ = next(s for s in steps if s.startswith(f"name: {save}\n"))
        assert "uses: ./.github/actions/save-accounts\n" in step_, workflow.name
    action = (ROOT / ".github" / "actions" / "save-accounts" / "action.yml").read_text(encoding="utf-8")
    opened = action[action.index("- name: Open the pull request") :]
    assert "GH_TOKEN: ${{ steps.app.outputs.token }}" in opened and "github.token" not in opened
    assert "merge-when-green.sh" in opened  # set to merge itself (test_every_bot_pr_is_set_to_merge_itself…)
    assert not re.search(r"git push\b[^\n]*\bmain\b", action)


def test_cron_job_org_starts_every_sweep_and_github_schedules_none():
    """Every sweep, 3:00 included, is started by cron-job.org (the owner, 9 Oct 2026: GitHub's own schedule never fired
    here while the repository was private, and it starts late or drops runs). A `schedule:` trigger next to a
    cron-job.org job would run that sweep twice."""
    assert "schedule:" not in SWEEP
    assert config.SWEEP_TRIGGER == "cron-job.org"
    assert config.SWEEP_TIMES == ("03:00", "06:30", "21:00")


def wait_step_script(name: str = "Make sure the last data PR merged") -> str:
    """A step's commands (step 1b's by default), as the runner gets them (bash -e), with no pause between its checks."""
    job = SWEEP[step(name) :]
    job = job[: job.index("\n      - ", 1)]
    lines = job[job.index("run: |\n") + len("run: |\n") :].splitlines()
    script = []
    for line in lines:
        if line and not line.startswith(" " * 10):  # past the block: the next step's comments
            break
        script.append(line[10:])
    return "\n".join(script).replace("sleep 30", "sleep 0")


def bash() -> str:
    """The runner's shell: bash; on Windows, Git's (`bash` there can be WSL's)."""
    git = shutil.which("git")
    if os.name == "nt" and git:
        found = [folder / "bin" / "bash.exe" for folder in Path(git).resolve().parents]
        return str(next(path for path in found if path.exists()))
    return "bash"


# As on the runner: no line-ending conversion (Windows' default would make every line of a file differ).
NO_CRLF = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.autocrlf", "GIT_CONFIG_VALUE_0": "false"}


def fake_gh(tmp_path: Path, answers: list[str]) -> dict[str, str]:
    """A fake `gh` that gives these answers in turn ("fail" for an error, "none" for no output; the last repeats) and
    counts its calls in tmp_path/"calls": the environment to run a script with it first on the PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    given = tmp_path / "answers"
    given.write_text("\n".join(answers) + "\n", encoding="utf-8", newline="\n")
    calls, answers_file = (tmp_path / "calls").as_posix(), given.as_posix()
    fake = bin_dir / "gh"
    fake.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{calls}"; n=$(wc -l < "{calls}")\n'
        f'answer=$(sed -n "${{n}}p" "{answers_file}"); [ -n "$answer" ] || answer=$(tail -n 1 "{answers_file}")\n'
        'if [ "$answer" = fail ]; then echo "HTTP 502" >&2; exit 1; fi\n'
        'if [ "$answer" != none ]; then echo "$answer"; fi\n',
        encoding="utf-8",
        newline="\n",
    )
    fake.chmod(0o755)
    return {"PATH": f"{bin_dir.as_posix()}:/usr/bin:/bin:/mingw64/bin", "HOME": tmp_path.as_posix()} | NO_CRLF


def gh_calls(tmp_path: Path, command: str = "") -> int:
    """How many times the fake `gh` was called (with `command`: only calls starting with it, e.g. "pr merge")."""
    return sum(1 for line in (tmp_path / "calls").read_text().splitlines() if line.startswith(command))


def run_wait(tmp_path: Path, gh_answers: list[str], minutes: int, bot: bool = False) -> tuple[int, str]:
    """Run the wait with a fake `gh` (fake_gh's answers); `bot`: with the bot's token (step 1b's own), so it can set a
    waiting data PR back to merge itself."""
    script = tmp_path / "wait.sh"
    env = fake_gh(tmp_path, gh_answers)
    script.write_text(wait_step_script(), encoding="utf-8", newline="\n")
    report = tmp_path / "health.md"
    env |= {
        "SITE_OWNER": "pa-bailar",
        "SITE_REPO": "pa-bailar.github.io",
        "OPEN_DATA_PR_WAIT_MINUTES": str(minutes),
        "HEALTH_REPORT_FILE": report.as_posix(),
        "BOT_TOKEN": "bot-token" if bot else "",
        "GITHUB_WORKSPACE": ROOT.as_posix(),
        "MERGE_RETRY_WAITS": "0",
    }
    done = subprocess.run([bash(), "-e", script.as_posix()], env=env, capture_output=True, text=True, check=False)
    return done.returncode, report.read_text(encoding="utf-8") if report.exists() else ""


def test_the_wait_tries_again_when_githubs_api_fails(tmp_path):
    """12 Nov 2026: the step runs under bash -e, so one failed call to GitHub's API ended it, and with it the whole
    sweep (lost sweeps aren't made up)."""
    code, report = run_wait(tmp_path, ["fail", "fail", "none"], minutes=20)
    assert code == 0 and report == "" and gh_calls(tmp_path) == 3


def test_the_wait_tells_an_api_that_never_answers_from_an_open_pr(tmp_path):
    code, report = run_wait(tmp_path / "api", ["fail"], minutes=0)
    assert code == 1 and "didn't list the site repository's pull requests" in report
    code, report = run_wait(tmp_path / "pr", ["https://github.com/pa-bailar/pa-bailar.github.io/pull/1"], minutes=0)
    assert code == 1 and "A data PR has not merged" in report and "/pull/1" in report


def git(*args: str, cwd: Path) -> str:
    """Git as on the runner (NO_CRLF), with an author for commits."""
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args]
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=True, env=os.environ | NO_CRLF).stdout


def test_an_added_account_goes_on_main_as_it_is_after_an_earlier_accounts_pr(tmp_path):
    """12 Nov 2026: every admin addition goes at the same spot of accounts.txt, so a second accounts PR opened before
    the first merged, or from a copy older than main (a sweep's, taken when it started), conflicted and never merged,
    while its answer said "Agregué". The PR now waits for an earlier one and is built on main as it is."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "-b", "main", cwd=seed)
    (seed / "accounts.txt").write_text("vieja\n# Added with the admin tools\n", encoding="utf-8", newline="\n")
    git("add", "accounts.txt", cwd=seed)
    git("commit", "-qm", "seed", cwd=seed)
    origin = tmp_path / "origin.git"
    git("clone", "-q", "--bare", seed.as_posix(), origin.as_posix(), cwd=tmp_path)
    run_copy = tmp_path / "run"  # the run's copy, shallow like actions/checkout's
    git("clone", "-q", "--depth=1", origin.as_uri(), run_copy.as_posix(), cwd=tmp_path)

    other = tmp_path / "other"  # meanwhile an earlier accounts PR merges: "uno" at the section's end
    git("clone", "-q", origin.as_posix(), other.as_posix(), cwd=tmp_path)
    with (other / "accounts.txt").open("a", encoding="utf-8", newline="\n") as file:
        file.write("uno\n")
    git("commit", "-qam", "add uno", cwd=other)
    git("push", "-q", "origin", "main", cwd=other)

    with (run_copy / "accounts.txt").open("a", encoding="utf-8", newline="\n") as file:
        file.write("dos\n")  # this run's addition, at the same spot

    env = fake_gh(tmp_path, ["1", "0"])  # an earlier accounts PR open at first, then merged
    env |= {"GITHUB_REPOSITORY": "pa-bailar/backend", "SAVE_ACCOUNTS_PAUSE_SECONDS": "0"}
    script = ROOT / ".github" / "actions" / "save-accounts" / "on-main.sh"
    pr_copy = tmp_path / "pr"
    command = [bash(), script.as_posix(), "accounts/run-1-1", pr_copy.as_posix()]
    done = subprocess.run(command, cwd=run_copy, env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert gh_calls(tmp_path) == 2  # it waited for the earlier PR
    lines = (pr_copy / "accounts.txt").read_text(encoding="utf-8").splitlines()
    assert lines == ["vieja", "# Added with the admin tools", "uno", "dos"]
    added = [line for line in git("diff", "-U0", "HEAD", cwd=pr_copy).splitlines() if line.startswith("+")]
    assert added == ["+++ b/accounts.txt", "+dos"]  # only this run's line: no conflict with main


MERGE_WHEN_GREEN = ROOT / ".github" / "scripts" / "merge-when-green.sh"


def run_merge_when_green(tmp_path: Path, gh_answers: list[str]) -> subprocess.CompletedProcess[str]:
    """merge-when-green.sh with a fake `gh` (fake_gh's answers), without its pauses."""
    env = fake_gh(tmp_path, gh_answers) | {"MERGE_RETRY_WAITS": "0 0"}
    command = [bash(), MERGE_WHEN_GREEN.as_posix(), "https://github.com/pa-bailar/pa-bailar.github.io/pull/331"]
    return subprocess.run(command, env=env, capture_output=True, text=True, check=False)


def test_a_data_pr_is_set_to_merge_itself_after_github_fails_once(tmp_path):
    """23 Nov 2026: `gh pr merge --auto` met GitHub's "Something went wrong" once, right after the data PR was opened;
    the PR would never have merged, and every later sweep would have waited on it and failed."""
    done = run_merge_when_green(tmp_path, ["fail", "no", "none"])  # set: fails; not set; set again: works
    assert done.returncode == 0, done.stderr
    assert gh_calls(tmp_path) == 3


def test_a_try_whose_answer_was_lost_counts_when_the_pr_is_set(tmp_path):
    done = run_merge_when_green(tmp_path, ["fail", "yes"])  # the error came back, but GitHub had set it
    assert done.returncode == 0, done.stderr
    assert gh_calls(tmp_path) == 2


def test_a_pr_that_never_could_be_set_fails_and_says_so(tmp_path):
    done = run_merge_when_green(tmp_path, ["fail"])
    assert done.returncode == 1
    assert gh_calls(tmp_path) == 6  # three tries (two waits), each with its check
    assert "couldn't be set to merge itself" in done.stdout


def test_every_bot_pr_is_set_to_merge_itself_through_the_script():
    """No workflow or action calls `gh pr merge --auto` itself: one failure from GitHub there left a PR unmerged. (Step
    13's plain merge, of a PR whose checks passed, is the other way in.)"""
    github = ROOT / ".github"
    direct = [
        path.relative_to(ROOT).as_posix()
        for path in github.rglob("*")
        if path.is_file()
        and path != MERGE_WHEN_GREEN
        and re.search(r"gh pr merge[^\n]*--auto", path.read_text(encoding="utf-8"))
    ]
    assert direct == []
    action = (github / "actions" / "save-accounts" / "action.yml").read_text(encoding="utf-8")
    assert "merge-when-green.sh" in action and "merge-when-green.sh" in SWEEP


def run_merge_wait(tmp_path: Path, gh_answers: list[str], minutes: int = 20) -> tuple[int, str]:
    """Run step 13 (the wait for this run's data PR) with a fake `gh` (fake_gh's answers: "<state> <mergeStateStatus>"
    for a look, "none" for a merge that works)."""
    script = tmp_path / "merge.sh"
    script.write_text(wait_step_script("Wait for the data PR to merge"), encoding="utf-8", newline="\n")
    report = tmp_path / "health.md"
    env = fake_gh(tmp_path, gh_answers) | {
        "PR_URL": "https://github.com/pa-bailar/pa-bailar.github.io/pull/365",
        "MERGE_TIMEOUT_MINUTES": str(minutes),
        "HEALTH_REPORT_FILE": report.as_posix(),
    }
    done = subprocess.run([bash(), "-e", script.as_posix()], env=env, capture_output=True, text=True, check=False)
    return done.returncode, report.read_text(encoding="utf-8") if report.exists() else ""


def test_every_sweep_waits_for_its_own_data_pr():
    """A sweep that succeeded means its data is on the site (CONTEXT.md §7): until 5 Dec 2026 only an owner's request
    waited, and a PR GitHub didn't merge was found by the next sweep, which failed on it."""
    wait = SWEEP[step("Wait for the data PR to merge") :]
    condition = wait[: wait.index("run: |")]
    assert "steps.pr.outputs.url != ''" in condition and "inputs.issue" not in condition
    assert step("Save the sweep state") < step("Wait for the data PR to merge") < step("Report to the health check")


def test_a_data_pr_that_merged_itself_ends_the_wait(tmp_path):
    code, _ = run_merge_wait(tmp_path, ["OPEN BLOCKED", "MERGED CLEAN"])  # ci running, then merged by GitHub
    assert code == 0
    assert gh_calls(tmp_path, "pr merge") == 0


def test_a_green_data_pr_github_didnt_merge_is_merged_by_the_sweep(tmp_path):
    """5 Dec 2026: GitHub turned #365's auto-merge off two seconds after its ci passed. CLEAN twice: merged here."""
    code, _ = run_merge_wait(tmp_path, ["OPEN BLOCKED", "OPEN CLEAN", "OPEN CLEAN", "none", "MERGED CLEAN"])
    assert code == 0
    assert gh_calls(tmp_path, "pr merge") == 1


def test_a_failed_look_or_merge_is_tried_again(tmp_path):
    answers = ["fail", "OPEN CLEAN", "OPEN CLEAN", "fail", "OPEN CLEAN", "none", "MERGED CLEAN"]
    code, _ = run_merge_wait(tmp_path, answers)
    assert code == 0
    assert gh_calls(tmp_path, "pr merge") == 2


def test_a_data_pr_whose_ci_fails_fails_the_run_and_says_so(tmp_path):
    code, report = run_merge_wait(tmp_path, ["OPEN BLOCKED"], minutes=0)
    assert code == 1
    assert "did not merge within 0 minutes" in report
    assert gh_calls(tmp_path, "pr merge") == 0  # never merged past its checks


def test_a_closed_data_pr_fails_the_run(tmp_path):
    code, _ = run_merge_wait(tmp_path, ["CLOSED CLEAN"])
    assert code == 1


PR_365 = "https://github.com/pa-bailar/pa-bailar.github.io/pull/365"


def test_the_wait_sets_a_data_pr_github_stopped_back_to_merge_itself(tmp_path):
    """5 Dec 2026: GitHub turned #365's auto-merge off two seconds after its ci passed; the 3:00 and 6:30 sweeps waited
    on it and failed. Listed open, not set to merge itself, set again, then merged: the run goes on."""
    code, _ = run_wait(tmp_path, [PR_365, "false", "none", "none"], minutes=20, bot=True)
    assert code == 0
    assert gh_calls(tmp_path) == 4  # the list, the PR's setting, setting it, the list again (empty)


def test_the_wait_leaves_a_data_pr_already_set_to_merge_itself(tmp_path):
    code, _ = run_wait(tmp_path, [PR_365, "true", "none"], minutes=20, bot=True)
    assert code == 0
    assert gh_calls(tmp_path) == 3  # the list, the PR's setting (set: left alone), the list again


def test_the_wait_sets_a_data_pr_again_once_a_run_and_still_stops_on_one_that_wont_merge(tmp_path):
    """A PR set again that still doesn't merge (its ci failed) stops the run as before, set only once."""
    code, report = run_wait(tmp_path, [PR_365, "false", "none", PR_365], minutes=0, bot=True)
    assert code == 1
    assert "A data PR has not merged" in report
    assert gh_calls(tmp_path, "pr view") == 1 and gh_calls(tmp_path, "pr merge") == 1


def test_without_the_bots_token_the_wait_only_waits(tmp_path):
    code, _ = run_wait(tmp_path, [PR_365, "none"], minutes=20)
    assert code == 0
    assert gh_calls(tmp_path) == 2

"""One-shot GitHub delivery and independent readback for the authorized branch."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import quote, urlencode
import uuid

from .environment import detect_environment
from .project_git import _git
from .socrates import DeliveryUnsupported, ProviderOutcome, ProviderReservation, _hex, _require, _target


class _GitHubHTTPError(ValueError):
    def __init__(self, method: str, status: int, *, branch_unprotected: bool = False, rate_limited: bool = False):
        rate_limited = rate_limited or status == 429
        suffix = " (rate limited)" if rate_limited else ""
        super().__init__(f"GitHub {method} returned HTTP {status}{suffix}")
        self.status = status
        self.branch_unprotected = branch_unprotected
        self.rate_limited = rate_limited


class DeliveryGit:
    def __init__(self, root: Path, *, timeout: float = 30):
        self.root = root
        self.deadline = time.monotonic() + timeout
        self.environment = detect_environment()
        if self.environment.kind not in {"windows", "wsl", "linux"} or not shutil.which("git") or not self.environment.bash_path:
            raise DeliveryUnsupported("Delivery needs a supported host, Git and detected Bash")
        _require(Path(self.git("rev-parse", "--show-toplevel")).resolve() == root, "Delivery requires the exact repository root")
        _require(self.git("rev-parse", "--is-shallow-repository") == "false"
                 and not os.path.lexists(self.git("rev-parse", "--path-format=absolute", "--git-path", "info/grafts")),
                 "Delivery needs complete, ungrafted Git history")

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        _require(remaining > 0, "Scoped Git/GitHub command budget exhausted")
        return remaining

    def git(self, *args: str) -> str:
        try:
            return _git(self.root, self.environment, "--no-replace-objects", *args,
                        timeout=self.remaining()).decode("utf-8").rstrip("\r\n")
        except (OSError, ValueError) as error:
            raise ValueError(f"Git did not establish successful {args[0]}") from error

    def target(self, target: dict) -> tuple[str, str, str]:
        _require(_target(target), "Invalid scoped GitHub target")
        repo, remote, branch = target["repository"], target["remote"], target["branch"]
        _require(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", remote)
                 and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9][a-z0-9._-]{0,99}", repo)
                 and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}", target["delivery_actor"])
                 and branch.casefold() not in {"head", "main"}
                 and 0 < len(branch) <= 240 and self.git("check-ref-format", "--branch", branch) == branch,
                 "Invalid repository, remote, actor or task branch spelling")
        allowed = {f"https://github.com/{repo}{ending}" for ending in ("", ".git")}
        for flags in ((), ("--push",)):
            _require(self.git("remote", "get-url", *flags, "--all", "--", remote) in allowed,
                     "Fetch and push remote must each be the exact credential-free GitHub HTTPS repository")
        mirror = _git(self.root, self.environment, "config", "--bool", "--get", f"remote.{remote}.mirror",
                      allowed=(0, 1), timeout=self.remaining())
        _require(mirror.strip() != b"true", "Mirror remotes are outside the delivery scope")
        return repo, remote, branch

    def oid(self, ref: str) -> str:
        value = self.git("rev-parse", "--verify", ref)
        _require(_hex(value, 40), "Unrecognized Git object ID")
        return value

    def tip(self, remote: str, branch: str) -> str | None:
        ref = f"refs/heads/{branch}"
        observation = self.git("ls-remote", "--refs", "--", remote, ref)
        if not observation:
            return None
        oid, _, name = observation.partition("\t")
        _require(_hex(oid, 40) and name == ref, "Ambiguous remote Git branch observation")
        return oid

    def clean_branch(self) -> str:
        _require(not self.git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"),
                 "Worktree is not clean")
        return self.git("symbolic-ref", "--quiet", "HEAD")

    def ancestor(self, before: str, after: str) -> None:
        _require(_hex(before, 40) and _hex(after, 40), "Invalid ancestry objects")
        self.git("merge-base", "--is-ancestor", before, after)

    def _origin_main(self) -> str | None:
        ref = "refs/remotes/origin/main"
        row = self.git("for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)", "--", ref)
        if not row:
            return None
        name, _, rest = row.partition("\t")
        oid, sep, symref = rest.partition("\t")
        _require(name == ref and sep and not symref and _hex(oid, 40),
                 "Cannot verify the exact direct origin/main tracking ref")
        return oid

    def initial(self, start: dict, task: str) -> None:
        from .task_specs import package_path

        _, remote, branch = self.target(start["target"])
        evidence = (package_path(self.root, task) / "evidence").relative_to(self.root).as_posix() + "/"
        _require(not self.git("status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=none")
                 and all(path.startswith(evidence) for path in self.git("ls-files", "--others", "--exclude-standard", "-z").split("\0") if path)
                 and self.git("symbolic-ref", "--quiet", "HEAD") == f"refs/heads/{branch}" and self.oid("HEAD") == start["base"]
                 == self.oid("refs/heads/main") == self.tip(remote, "main"),
                 "Implementation did not start on the clean task branch from verified synchronized main")

    def freeze(self, start: dict, *, write: bool = False) -> dict:
        from .socrates import _verify_candidate, _CANDIDATE_DIFF_ARGS

        _, remote, _ = self.target(start["target"])
        task = start["task_id"]
        comparison = self.oid("refs/heads/main")
        _require(self.tip(remote, "main") == comparison, "Local comparison is not current remote main")
        bases = self.git("merge-base", "--all", comparison, "HEAD").splitlines()
        _require(len(bases) == 1 and _hex(bases[0], 40), "No unique whole-branch merge base")
        merge_base = bases[0]
        if write:
            for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
                path = self.git("rev-parse", "--path-format=absolute", "--git-path", name)
                _require(not os.path.lexists(path), "An existing Git operation blocks candidate freeze")
            staged = _git(self.root, self.environment, "--no-replace-objects", "diff", *_CANDIDATE_DIFF_ARGS,
                          "--cached", merge_base, "--", timeout=self.remaining())
            _require(hashlib.sha256(staged).hexdigest() == start["diff_sha256"],
                     "Stage only the exact verified candidate before freeze")
            _require(not self.git("diff", "--no-ext-diff", "--no-textconv", "--name-only", "--"),
                     "Unstaged tracked changes block freeze")
            if self.git("diff", "--cached", "--name-only", "HEAD", "--"):
                self.git("commit", "-m", f"Freeze candidate for {task}")
        result = {key: start[key] for key in ("target", "base", "diff_sha256")} | {
            "head": self.oid("HEAD"), "comparison": comparison, "merge_base": merge_base}
        _verify_candidate(self.root, task, result)
        return result

    def local(self, phase: str, start: dict, *, write: bool = False) -> dict:
        _, remote, branch = self.target(start["target"])
        local_ref, task_ref = "refs/heads/main", f"refs/heads/{branch}"
        integration = start["integration_commit"]
        _require(_hex(integration, 40), "Invalid integration commit")
        checkout = self.clean_branch()
        main = self.oid(local_ref)
        tracking_before = None
        if write and phase == "sync":
            _require(checkout in (local_ref, task_ref) and main == start["local_main"]
                     and self.tip(remote, "main") == start["remote_main"], "Main or checkout changed before synchronization")
            self.git("fetch", "--no-tags", "--no-recurse-submodules", "--no-prune", "--no-prune-tags", "--no-auto-maintenance",
                     "--refmap=", "--", remote, local_ref)
            upstream = self.oid("FETCH_HEAD")
            _require(upstream == start["remote_main"], "Fetched main changed before synchronization")
            self.ancestor(main, upstream)
            self.ancestor(integration, upstream)
            if remote == "origin":
                tracking_before = self._origin_main()
                if tracking_before is not None:
                    self.ancestor(tracking_before, upstream)
            if checkout != local_ref:
                self.git("-c", "submodule.recurse=false", "checkout", "--no-overwrite-ignore", "main")
            _require(self.clean_branch() == local_ref and self.oid(local_ref) == main, "Main changed before fast-forward")
            self.git("-c", "submodule.recurse=false", "merge", "--ff-only", "--no-overwrite-ignore", "--", upstream)
        if write and phase == "cleanup":
            _require(checkout == local_ref and main == start["local_main"]
                     and self.oid(task_ref) == start["branch_head"] == start["head"], "Branch or clean main changed before cleanup")
            self.ancestor(integration, main)
            # Safe branch deletion uses the configured same-name upstream.
            # For squash/rebase, that upstream must still identify the reviewed
            # branch exactly; never use forced deletion to bypass Git.
            _require(self.oid(f"refs/remotes/{remote}/{branch}") == start["head"]
                     and self.git("for-each-ref", "--format=%(upstream)", "--", task_ref)
                     == f"refs/remotes/{remote}/{branch}"
                     and self.tip(remote, branch) in (None, start["head"]),
                     "Safe deletion cannot verify the reviewed branch and its upstream")
            self.git("branch", "-d", "--", branch)
        main = self.oid(local_ref)
        _require(self.clean_branch() == local_ref, "Clean main checkout was not established")
        self.ancestor(integration, main)
        checked = {"checkout": "main", "remote": remote, "local_main": main, "clean": True,
                   "integration_commit": integration, "integration_in_main": True}
        if phase == "sync":
            _require(main == start["remote_main"] == self.tip(remote, "main"), "Local main differs from the verified remote tip")
            self.ancestor(start["local_main"], main)
            if remote == "origin":
                # The exact fetch intentionally bypasses configured refmaps. After
                # proving the fast-forward, update only this authorized remote's main.
                if write and tracking_before != main:
                    try:
                        self.git("update-ref", "--no-deref", "refs/remotes/origin/main", main, tracking_before or "0" * 40)
                    except ValueError:
                        raise ValueError("Local main fast-forward verified, but origin/main tracking update was not confirmed") from None
                _require(self._origin_main() == main, "origin/main does not match verified synchronized main")
                checked["origin_main"] = main
            return {**checked, "previous_main": start["local_main"], "fast_forward_only": True}
        _require(main == start["local_main"] and not self.git("for-each-ref", "--format=%(refname)", "--", task_ref),
                 "Task branch removal and unchanged main were not established")
        return {**checked, "branch_absent": True}


class GitHubDelivery:
    def __init__(self, root: Path):
        self.root = root

    @staticmethod
    def _credential() -> str:
        token = os.environ.get("GH_TOKEN", "")
        if not re.fullmatch(r"[A-Za-z0-9_]{20,255}", token):
            raise DeliveryUnsupported("Scoped GitHub delivery requires an explicit GH_TOKEN for the authorized non-bypass user")
        return token

    @staticmethod
    def _process_env() -> dict:
        # No proxy, CA, Git config, credential, debug or loader overrides.
        return {k: v for k, v in os.environ.items() if k.upper() in
                {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "PATHEXT", "TMP", "TEMP", "TMPDIR"}}

    def _api(self, endpoint: str, *, timeout: float, token: str, method: str = "GET", body: dict | None = None,
             complete: bool = False) -> object:
        binary = shutil.which("gh")
        if not binary or (os.name == "nt" and Path(binary).suffix.lower() != ".exe"):
            raise DeliveryUnsupported("GitHub delivery requires an executable gh CLI")
        with tempfile.TemporaryDirectory(prefix="fabric-gh-") as home:
            env = self._process_env()
            env.update(GH_TOKEN=token, GH_CONFIG_DIR=home, HOME=home, USERPROFILE=home,
                       GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
            args = [binary, "api", "--include", "--hostname", "github.com", "--method", method,
                    "-H", "X-GitHub-Api-Version: 2022-11-28", endpoint]
            try:
                if body is not None:
                    args += ["--input", "-"]
                result = subprocess.run(args, cwd=home, env=env, input=json.dumps(body).encode() if body is not None else b"",
                                        capture_output=True, timeout=timeout, check=False)
            except subprocess.TimeoutExpired:
                raise ValueError(f"GitHub {method} timed out") from None
            except (OSError, subprocess.SubprocessError):
                raise ValueError(f"GitHub {method} transport failed") from None
            parts = re.split(rb"\r?\n\r?\n", result.stdout, maxsplit=1)
            status = re.match(rb"HTTP/[0-9.]+ ([0-9]{3})(?:\s|$)", parts[0])
            _require(status is not None and len(parts) == 2, f"GitHub {method} returned no verifiable HTTP response")
            code = int(status[1])
            try:
                payload = json.loads(parts[1])
            except ValueError:
                payload = None
            if not 200 <= code < 300:
                message = payload.get("message") if isinstance(payload, dict) else None
                headers = parts[0].lower().splitlines()
                rate_limited = code == 429 or code == 403 and (
                    any(h.startswith(b"retry-after:") or h.partition(b":")[0] == b"x-ratelimit-remaining"
                        and h.partition(b":")[2].strip() == b"0" for h in headers)
                    or isinstance(message, str) and "rate limit" in message.lower())
                raise _GitHubHTTPError(method, code, branch_unprotected=(code == 404 and message == "Branch not protected"),
                                       rate_limited=rate_limited)
            _require(result.returncode == 0 and payload is not None, f"GitHub {method} response could not be verified")
            _require(not complete or not any(b'rel="next"' in line.lower() for line in parts[0].splitlines()
                                             if line.lower().startswith(b"link:")),
                     "GitHub observation is incomplete within the bounded page")
            return payload

    def _actor(self, expected: dict, timeout: float, token: str) -> None:
        actor = self._api("user", timeout=timeout, token=token)
        _require(isinstance(actor, dict) and isinstance(actor.get("login"), str)
                 and actor["login"].lower() == expected["target"]["delivery_actor"],
                 "GitHub authenticated actor does not match the owner decision")

    def _pr(self, value: object, expected: dict, *, merged: bool = False) -> dict:
        repo, branch = expected["target"]["repository"], expected["target"]["branch"]
        _require(isinstance(value, dict) and type(value.get("number")) is int and value["number"] > 0
                 and (value.get("state") == "closed" and value.get("merged") is True and value.get("merged_at")
                      if merged else value.get("state") == "open" and not value.get("merged_at")),
                 "GitHub PR state differs from the reserved action")
        head, base = value["head"], value["base"]
        _require(head["repo"]["full_name"].lower() == base["repo"]["full_name"].lower() == repo
                 and head["ref"] == branch and head["sha"] == expected["head"] and base["ref"] == "main",
                 "GitHub PR differs from the exact repository/base/source/head")
        return {"number": value["number"], "repository": repo, "head_repository": repo, "branch": branch,
                "head": head["sha"], "base": "main", "state": "merged" if merged else "open"}

    def _context(self, expected: dict, timeout: float):
        git = DeliveryGit(self.root, timeout=timeout)
        repo, remote, branch = git.target(expected["target"])
        token = self._credential()
        self._actor(expected, git.remaining(), token)

        def api(endpoint, **kwargs):
            return self._api(f"repos/{repo}" + (f"/{endpoint}" if endpoint else ""),
                             timeout=git.remaining(), token=token, **kwargs)

        return git, repo, remote, branch, token, api

    @staticmethod
    def _ref(api, branch: str) -> str:
        value = api(f"git/ref/heads/{quote(branch, safe='/')}")
        _require(value["ref"] == f"refs/heads/{branch}" and _hex(value["object"]["sha"], 40),
                 "GitHub did not establish the exact remote branch")
        return value["object"]["sha"]

    @staticmethod
    def _existing_push_ref(api, branch: str) -> None:
        dest = f"refs/heads/{branch}"
        values = api(f"git/matching-refs/heads/{quote(branch, safe='/')}", complete=True)
        _require(isinstance(values, list) and all(isinstance(v, dict) and isinstance(v.get("ref"), str) for v in values),
                 "GitHub did not return a valid remote ref lookup")
        exact = [v for v in values if v["ref"] == dest]
        _require(exact, "Same-name remote task branch is absent; scoped push will not create it")
        _require(len(exact) == 1 and exact[0]["object"]["type"] == "commit" and _hex(exact[0]["object"]["sha"], 40),
                 "GitHub did not establish one exact existing task-branch commit")

    @staticmethod
    def _upstream(git, remote: str, branch: str, expected: dict, *, published: bool) -> None:
        ref = f"refs/heads/{branch}"
        upstream = git.git("for-each-ref", "--format=%(upstream)", "--", ref)
        same = f"refs/remotes/{remote}/{branch}"
        config = tuple(_git(git.root, git.environment, "config", "--get-all", f"branch.{branch}.{key}",
                            allowed=(0, 1), timeout=git.remaining()).splitlines() for key in ("remote", "merge"))
        _require(config in (([], []), ([remote.encode()], [ref.encode()])),
                 "Existing branch upstream configuration is not the exact scoped remote and ref")
        _require(git.oid(ref) == expected["head"] and upstream in ("", same),
                 "Local task ref changed or has a different upstream")
        if published:
            _require(upstream == same and git.oid(same) == expected["head"],
                     "Git did not confirm the same-name upstream at the reviewed tip")

    @contextmanager
    def _git_transport(self, git, actor: str, token: str):
        binary = shutil.which("git")
        if not binary or (os.name == "nt" and Path(binary).suffix.lower() != ".exe"):
            raise DeliveryUnsupported("Scoped Git transport requires an executable native Git")
        with tempfile.TemporaryDirectory(prefix="fabric-git-") as name:
            home = Path(name)
            (home / "template").mkdir()
            env = self._process_env()
            env.update(HOME=name, USERPROFILE=name, CURL_HOME=name, XDG_CONFIG_HOME=name,
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                       GIT_TERMINAL_PROMPT="0", GIT_ATTR_NOSYSTEM="1", LC_ALL="C")

            def run(*args, data=None):
                source = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
                try:
                    return subprocess.run([binary, *args], cwd=home, env=env, **source,
                                          capture_output=True, timeout=git.remaining(), check=True).stdout
                except (OSError, subprocess.SubprocessError):
                    raise ValueError("Scoped Git transport did not return a successful result") from None

            run("init", "--bare", "--object-format=sha1", "--template", str(home / "template"), "transport.git")
            # GitHub HTTPS accepts the personal token as the Basic password.
            # The same user/token verified by /user is the only credential in
            # this HTTPS process. Empty private home, empty helpers and no redirects.
            header = base64.b64encode(f"{actor}:{token}".encode("ascii")).decode("ascii")
            settings = {"http.extraHeader": f"Authorization: Basic {header}", "http.followRedirects": "false",
                        "http.sslVerify": "true", "credential.helper": "", "credential.interactive": "false",
                        "protocol.allow": "never", "protocol.https.allow": "always", "push.followTags": "false"}
            env["GIT_CONFIG_COUNT"] = str(len(settings))
            for index, (key, value) in enumerate(settings.items()):
                env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
            yield run, env

    def _push(self, git, repo: str, branch: str, expected: dict, token: str, api) -> None:
        hooks = git.git("rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-push")
        configured_hooks = _git(self.root, git.environment, "config", "--get-all", "core.hooksPath",
                                allowed=(0, 1), timeout=git.remaining())
        _require(not configured_hooks and not os.path.lexists(hooks),
                 "Isolated transport cannot run configured project push hooks")
        objects = Path(git.git("rev-parse", "--path-format=absolute", "--git-path", "objects")).resolve()
        _require(objects.is_dir() and (";" if os.name == "nt" else ":") not in str(objects)
                 and git.git("rev-parse", "--show-object-format") == "sha1"
                 and git.git("rev-parse", "--is-shallow-repository") == "false",
                 "Scoped push requires a complete SHA-1 object store")
        head, dest = expected["head"], f"refs/heads/{branch}"
        with self._git_transport(git, expected["target"]["delivery_actor"], token) as (run, env):
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = objects.as_posix()
            # Positive existence check, not an atomic condition on Git's request.
            self._existing_push_ref(api, branch)
            run("--git-dir=transport.git", "--no-replace-objects", "push", "--porcelain", "--no-force",
                "--no-follow-tags", "--no-mirror", "--recurse-submodules=no", "--",
                f"https://github.com/{repo}.git", f"{head}:{dest}")

    def _preflight(self, phase: str, expected: dict, context) -> int | None:
        git, repo, remote, branch, token, api = context
        self._upstream(git, remote, branch, expected, published=phase != "publish")
        _require(self._ref(api, "main") == expected["comparison"], "Current remote main changed; a fresh whole-diff review is required")
        if phase == "publish":
            return None
        _require(self._ref(api, branch) == expected["head"], "Remote task branch differs from the reviewed tip")
        if phase == "pr":
            prs = api("pulls?" + urlencode({"head": f"{repo.split('/')[0]}:{branch}", "state": "open", "per_page": 100}))
            _require(isinstance(prs, list) and len(prs) <= 1, "Conflicting open PRs for the task branch")
            return self._pr(prs[0], expected)["number"] if prs else None
        _require(phase == "merge", "Unknown remote delivery phase")
        self._merge_preflight(api, repo, expected, personal_token=token.startswith(("ghp_", "github_pat_")))
        return None

    def _merge_preflight(self, api, repo: str, expected: dict, *, personal_token: bool) -> None:
        number = expected["pr"]["number"]
        method = expected.get("merge_method", "merge")
        _require(method in {"merge", "squash", "rebase"}, "Invalid direct merge method")

        def visibility(endpoint, label, **kwargs):
            try:
                return api(endpoint, **kwargs)
            except ValueError as error:
                raise DeliveryUnsupported(f"Direct merge could not inspect {label}: {error}") from None

        repository = visibility("", "repository permissions and allowed methods")
        permissions = repository.get("permissions", {})
        _require(repository["full_name"].lower() == repo and permissions.get("admin") is False
                 and permissions.get("maintain") is False and permissions.get("push") is True
                 and repository.get(f"allow_{method}_merge") is True,
                 "GitHub did not establish an allowed direct method and non-admin, non-maintainer push role")
        actor = expected["target"]["delivery_actor"]
        role = visibility(f"collaborators/{actor}/permission", "the actor's effective repository role")
        _require(role.get("permission") == "write" and role.get("role_name") == "write"
                 and role.get("user", {}).get("login", "").lower() == actor,
                 "GitHub could not exclude custom or elevated branch-policy bypass rights")
        rules = visibility("rules/branches/main?per_page=100", "effective main rules", complete=True)
        _require(isinstance(rules, list) and all(isinstance(rule.get("type"), str) and rule["type"] != "merge_queue"
                                                for rule in rules), "Main policy is unknown or requires a merge queue")
        # The branch rules endpoint returns active rules actually applied to
        # main, including inherited rules. Do not inspect off-branch rulesets.
        ids = [rule.get("ruleset_id") for rule in rules]
        _require(all(type(rule_id) is int and rule_id > 0 for rule_id in ids), "Effective main ruleset identity is unknown")
        for rule_id in sorted(set(ids)):
            label = f"applicable main ruleset {rule_id} bypass actors"
            try:
                detail = api(f"rulesets/{rule_id}?includes_parents=true")
            except ValueError as error:
                if isinstance(error, _GitHubHTTPError) and error.status in {401, 403, 404} and not error.rate_limited:
                    # GitHub can mask policy visibility with 404. The ruleset
                    # was observed as applicable; unreadable is not absent.
                    raise DeliveryUnsupported(
                        f"Direct merge unsupported for {repo}: scoped credential cannot read {label} ({error})") from None
                raise ValueError(f"Direct merge could not inspect {label}: {error}") from None
            _require(isinstance(detail, dict) and detail.get("id") == rule_id and detail.get("enforcement") == "active",
                     f"Effective main ruleset {rule_id} could not be verified")
            grants = detail.get("bypass_actors")
            if not isinstance(grants, list):
                raise DeliveryUnsupported(
                    f"Direct merge unsupported for {repo}: GitHub did not expose {label} to the scoped credential")
            for grant in grants:
                kind = grant.get("actor_type")
                unrelated = (kind in {"Integration", "DeployKey"} and personal_token
                             or kind == "OrganizationAdmin" and repository.get("owner", {}).get("type") == "User")
                _require(unrelated, f"Main ruleset {rule_id} has a bypass grant whose applicability to the actor is unresolved")
        base = api("branches/main")
        _require(base["name"] == "main" and base["commit"]["sha"] == expected["comparison"]
                 and type(base.get("protected")) is bool, "Current main comparison or protection is unknown")
        if base["protected"]:
            try:
                protection = api("branches/main/protection")
            except _GitHubHTTPError as error:
                if not error.branch_unprotected:
                    raise DeliveryUnsupported(f"Direct merge could not inspect classic main protection: {error}") from None
                protection = {}  # Explicit endpoint response, not an arbitrary 404.
            except ValueError as error:
                raise DeliveryUnsupported(f"Direct merge could not inspect classic main protection: {error}") from None
            _require(isinstance(protection, dict), "Classic main protection response is malformed")
            reviews = protection.get("required_pull_request_reviews", {})
            _require(isinstance(reviews, dict), "Classic main review policy is malformed")
            allowances = reviews.get("bypass_pull_request_allowances", {})
            _require(isinstance(allowances, dict) and allowances.keys() <= {"users", "teams", "apps"}
                     and all(isinstance(v, list) for v in allowances.values()), "Classic review bypass policy is malformed")
            _require(all(isinstance(user.get("login"), str) and user["login"].lower() != actor
                         for user in allowances.get("users", []))
                     and not allowances.get("teams") and (personal_token or not allowances.get("apps")),
                     "Classic main review bypass applies to the actor or cannot be excluded")
        pr = api(f"pulls/{number}")
        actual = self._pr(pr, expected)
        _require(all(actual.get(k) == v for k, v in expected["pr"].items() if k in actual)
                 and pr.get("draft") is False and pr.get("mergeable") is True and pr.get("mergeable_state") == "clean"
                 and "auto_merge" in pr and pr["auto_merge"] is None and pr["base"]["sha"] == expected["comparison"],
                 "PR is draft, changed, queued/automatic, or required review/check/mergeability gates are not clean")

    def prepare(self, phase: str, expected: dict, *, timeout: float) -> ProviderReservation | None:
        context = self._context(expected, timeout)
        number = self._preflight(phase, expected, context)
        if phase == "publish":
            self._existing_push_ref(context[-1], context[3])
        return ProviderReservation(uuid.uuid4().hex, context[1], expected["target"]["delivery_actor"], number)

    def current_comparison(self, expected: dict, *, timeout: float) -> str:
        git, repo, _, _, token, api = self._context(expected, timeout)
        comparison = self._ref(api, "main")
        objects = Path(git.git("rev-parse", "--path-format=absolute", "--git-path", "objects")).resolve()
        _require(objects.is_dir() and git.git("rev-parse", "--show-object-format") == "sha1",
                 "Exact main read requires a local SHA-1 object store")
        with self._git_transport(git, expected["target"]["delivery_actor"], token) as (run, env):
            # Only the object store is shared; no project refs, config, hooks
            # or FETCH_HEAD belong to this temporary Git repository.
            env["GIT_OBJECT_DIRECTORY"] = objects.as_posix()
            scope = ("--git-dir=transport.git", "--no-replace-objects")
            oid = comparison.encode("ascii")

            def object_type() -> bytes:
                return run(*scope, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                           data=oid + b"\n").strip()

            observed = object_type()
            if observed == oid + b" missing":
                run(*scope, "fetch", "--no-tags", "--no-recurse-submodules", "--no-prune", "--no-prune-tags",
                    "--no-auto-maintenance", "--no-write-fetch-head", "--refmap=", "--",
                    f"https://github.com/{repo}.git", comparison)
                _require(object_type() == oid + b" commit", "Exact remote main commit was not retrieved")
                _require(self._ref(api, "main") == comparison,
                         "Current remote main changed during exact comparison retrieval; observe again")
            else:
                _require(observed == oid + b" commit", "Exact remote main object is not a commit")
        return comparison

    def permits_send(self, phase: str, reservation: ProviderReservation, expected: dict, *, timeout: float) -> bool:
        # send() redoes all live checks with the exact credential used for the
        # actual invocation; do not cache an identity across processes.
        return (phase in {"publish", "pr", "merge"} and reservation.repository == expected["target"]["repository"]
                and reservation.actor == expected["target"]["delivery_actor"])

    def send(self, phase: str, reservation: ProviderReservation, expected: dict, *, timeout: float) -> dict:
        context = self._context(expected, timeout)
        git, repo, remote, branch, token, api = context
        number = self._preflight(phase, expected, context)
        _require(number == reservation.preexisting_pr, "Exact PR preflight changed before the reserved request")
        if phase == "publish":
            self._push(git, repo, branch, expected, token, api)
            _require(self._ref(api, branch) == expected["head"], "Push returned success but remote task ref differs")
            self._upstream(git, remote, branch, expected, published=False)
            tracking = f"refs/remotes/{remote}/{branch}"
            _require(not git.git("for-each-ref", "--format=%(symref)", "--", tracking),
                     "Symbolic tracking refs are outside the publication scope")
            old = git.git("for-each-ref", "--format=%(objectname)", "--", tracking)
            _require(not old or _hex(old, 40), "Ambiguous local tracking ref")
            git.git("update-ref", "--no-deref", tracking, expected["head"], old or "0" * 40)
            git.git("branch", f"--set-upstream-to={tracking}", "--", branch)
            return {"repository": repo, "head": expected["head"], "upstream": f"{remote}/{branch}"}
        if phase == "pr":
            raw = (api(f"pulls/{number}") if number is not None else api("pulls", method="POST", body={
                "title": f"Deliver {branch}", "head": branch, "base": "main", "draft": False}))
            _require(type(raw.get("number")) is int and raw["number"] > 0, "PR response lacks an exact resource number")
            scoped_ref = f"https://api.github.com/repos/{repo}/pulls/{raw['number']}"
            returned_ref = raw.get("url")
            valid_ref = isinstance(returned_ref, str) and re.fullmatch(
                r"https://api\.github\.com/repos/[A-Za-z0-9-]+/[A-Za-z0-9._-]+/pulls/[1-9][0-9]*", returned_ref)
            try:
                self._pr(raw, expected)
                matches = bool(valid_ref and returned_ref.lower() == scoped_ref
                               and (raw["number"] == number if number is not None
                                    else raw["user"]["login"].lower() == reservation.actor))
            except (ValueError, KeyError, TypeError, AttributeError):
                matches = False
            return {"number": raw["number"], "pr_ref": returned_ref if valid_ref else scoped_ref, "matches_expected": matches,
                    "provenance": "pre-existing" if number is not None else "created"}
        method = expected.get("merge_method", "merge")
        # GitHub's sha protects the head only. Base/policy preflight is not
        # atomic; the actual target and integration are checked after the PUT.
        result = api(f"pulls/{expected['pr']['number']}/merge", method="PUT",
                     body={"sha": expected["head"], "merge_method": method})
        _require(result.get("merged") is True and _hex(result.get("sha"), 40),
                 "Direct merge did not return an exact successful integration")
        return {"integration_commit": result["sha"], "merge_method": method, "number": expected["pr"]["number"]}

    def _integration(self, api, expected: dict, facts: dict) -> dict:
        commit, method, number = (facts[k] for k in ("integration_commit", "merge_method", "number"))
        pr = api(f"pulls/{number}")
        current = self._pr(pr, expected, merged=True)
        _require(current["number"] == expected["pr"]["number"] == number
                 and pr["merge_commit_sha"] == commit and pr["merged_by"]["login"].lower() == expected["target"]["delivery_actor"]
                 and pr.get("auto_merge") is None and method == expected.get("merge_method", "merge"),
                 "Merged PR target, actor, integration or method differs from the successful invocation")
        main = self._ref(api, "main")
        if main != commit:
            containment = api(f"compare/{commit}...{main}")
            _require(containment["merge_base_commit"]["sha"] == commit and containment["status"] == "ahead",
                     "Actual integration is not included in remote main")
        comparison, head = expected["comparison"], expected["head"]
        actual = api(f"git/commits/{commit}")
        _require(actual["sha"] == commit, "Unknown integration commit")
        parents = [p["sha"] for p in actual["parents"]]
        if method == "merge":
            _require(parents == [comparison, head], "Actual merge used a different comparison or reviewed head")
        elif method == "squash":
            _require(parents == [comparison], "Actual squash used a different comparison")
        else:
            original = api(f"compare/{expected['merge_base']}...{head}?per_page=1")
            series = api(f"compare/{comparison}...{commit}?per_page=64")
            count = original["ahead_by"]
            commits = series["commits"]
            _require(type(count) is int and 0 < count <= 64 and series["ahead_by"] == len(commits) == count
                     and series["status"] == "ahead" and series["merge_base_commit"]["sha"] == comparison,
                     "Actual rebase range is incomplete or used a different comparison")
            previous = comparison
            for item in commits:
                _require(_hex(item["sha"], 40) and [p["sha"] for p in item["parents"]] == [previous],
                         "Actual rebase range is not one attributable linear series")
                previous = item["sha"]
            _require(previous == commit and commits[-1]["parents"] == actual["parents"],
                     "Actual rebase does not end at the invocation's integration commit")
        return {**current, **facts, "integration_base": comparison, "remote_main": main,
                "merged_by": expected["target"]["delivery_actor"], "queued": False, "auto_merge": False}

    def confirm_receipt(self, phase: str, correlation: str, facts: dict, expected: dict, *, timeout: float) -> ProviderOutcome:
        git, repo, remote, branch, _, api = self._context(expected, timeout)
        if phase == "merge":
            return ProviderOutcome(correlation, self._integration(api, expected, facts))
        if phase == "pr":
            number = facts.get("number")
            _require(type(number) is int and number > 0, "Invalid successful PR response")
            scoped_ref = f"https://api.github.com/repos/{repo}/pulls/{number}"
            ref = facts.get("pr_ref", scoped_ref)
            _require(isinstance(ref, str) and ref.lower() == scoped_ref, f"PR #{number} invocation returned an out-of-scope reference")
            try:
                raw = api(f"pulls/{number}")
            except ValueError as error:
                raise ValueError(f"PR #{number} readback failed: {error}") from None
            try:
                current = self._pr(raw, expected)
            except (ValueError, KeyError, TypeError, AttributeError):
                actual = raw.get("head") if isinstance(raw, dict) else None
                oid = actual.get("sha") if isinstance(actual, dict) else None
                head = f"; actual head {oid}" if _hex(oid, 40) else ""
                raise ValueError(f"PR #{number} readback mismatches reviewed repository/base/source/head or open state{head}") from None
            _require(facts.get("matches_expected") is True and current["number"] == number
                     and (facts.get("provenance") == "pre-existing" or facts.get("provenance") == "created"
                          and raw.get("user", {}).get("login", "").lower() == expected["target"]["delivery_actor"]),
                     f"PR #{number} differs from the exact successful invocation or its actor")
            try:
                self._upstream(git, remote, branch, expected, published=True)
                remote_head = self._ref(api, branch)
            except ValueError as error:
                raise ValueError(f"PR #{number} read back, but the exact branch/upstream could not be verified: {error}") from None
            _require(remote_head == expected["head"], f"PR #{number} read back, but remote task ref differs from the reviewed tip")
            return ProviderOutcome(correlation, {**current, "provenance": facts["provenance"]})
        _require(phase == "publish", "No trusted receipt for this phase")
        self._upstream(git, remote, branch, expected, published=True)
        _require(self._ref(api, branch) == expected["head"], "Remote task ref no longer matches the reviewed tip")
        current = {"repository": repo, "head": expected["head"], "upstream": f"{remote}/{branch}"}
        _require(current == facts, "Current provider observations disagree with the exact successful invocation")
        return ProviderOutcome(correlation, current)

    def outcome(self, phase: str, correlation: str, *, timeout: float) -> None:
        # Current state alone is never correlated with a lost response.
        return None

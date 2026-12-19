"""How hexmind talks to agents. Two options, same interface: `await backend.run(agent, prompt) -> str`.

- DirectBackend: hexmind runs each agent's CLI in print mode itself. No hcom needed.
- HcomBackend: (phase 2) agents live in hcom, optionally in visible split terminals.
"""
from __future__ import annotations

import asyncio
import time
import sqlite3
import contextlib
import hashlib
import json
import logging
import os
import shlex
import shutil
import signal
import tempfile
import urllib.request
import uuid
from collections.abc import Callable

from .core import REGISTRY

from pathlib import Path
logger = logging.getLogger(__name__)

# Per-agent argv for a one-shot, non-interactive turn. Prompts go over stdin.
# Edits are auto-accepted so agents can actually do work in the room's folder.
# The bespoke CLIs below differ in protocol, so their argv is necessarily hand-written. The opencode
# family is uniform — same tool, different -m — so it is generated from the registry instead
# (see the DIRECT_CMDS.update below), which is what makes adding a model a models.toml edit.
DIRECT_CMDS: dict[str, list[str]] = {
    "claude": ["claude", "-p", "--permission-mode", "bypassPermissions"],
    "agy": ["agy", "--input-format", "stream-json", "--output-format", "stream-json",
            "--mode", "accept-edits", "--dangerously-skip-permissions", "--disable-slash-commands"],
    "codex": ["codex", "exec", "--sandbox", "workspace-write", "-a", "never", "--skip-git-repo-check",
              "--output-last-message", "{outfile}", "-"],
    # file edits allowed without prompting (like claude acceptEdits); shell and other tools stay denied
    "copilot": ["copilot", "-s", "--allow-tool=write"],
    # kimi's -p takes the prompt as an argv token, not stdin -- its only stdin-driven mode is the
    # much heavier ACP protocol, so very large prompts may hit an OS arg-length limit here unlike
    # every other member (see {prompt} substitution in DirectBackend.run).
    "kimi": ["kimi", "-p", "{prompt}", "--output-format", "stream-json"],
}

# Free OpenCode Zen models. Prompts go over stdin, so there is no argv length ceiling.
# --format json (plan WS-4) will replace the bare stdout read with a session-aware event stream.
# -m takes provider/model#variant, and Model.ref appends the declared variant, so the reasoning
# effort in models.toml actually reaches the CLI instead of only being shown on the /model card.
# Which keys came from the registry, so a mid-session profile can replace exactly these and leave the
# hand-written CLIs above alone (see models.publish).
GENERATED: set[str] = {n for n, m in REGISTRY.models.items() if m.cli == "opencode" and m.model}
DIRECT_CMDS.update({
    name: ["opencode", "run", "--auto", "-m", m.ref]
    for name, m in REGISTRY.models.items() if m.cli == "opencode" and m.model
})


# Local models served by Ollama. Text in, text out: no tools, no files.
# Generated from the registry so a model cannot be declared local in one file and CLI-only in another.
LOCAL_MODELS: dict[str, str] = {n: m.model for n, m in REGISTRY.models.items() if m.verify == "ollama"}
OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
MAX_OUTPUT_BYTES = 1_000_000
TERMINATE_GRACE_SECONDS = 1.5


async def _read_capped(stream: asyncio.StreamReader, limit: int = MAX_OUTPUT_BYTES) -> bytes:
    kept = bytearray()
    while chunk := await stream.read(65536):
        kept.extend(chunk)
        if len(kept) > limit:
            del kept[:len(kept) - limit]
    return bytes(kept)


async def _read_stream(
    stream: asyncio.StreamReader,
    agent: str,
    callback: Callable[[str, str], None] | None,
    limit: int = MAX_OUTPUT_BYTES,
) -> bytes:
    kept = bytearray()
    pending = bytearray()
    while chunk := await stream.read(65536):
        kept.extend(chunk)
        if len(kept) > limit:
            del kept[:len(kept) - limit]
        if callback is None:
            continue
        pending.extend(chunk)
        while b"\n" in pending:
            raw, _, pending = pending.partition(b"\n")
            try:
                callback(agent, raw.decode(errors="replace").rstrip("\r"))
            except (RuntimeError, TypeError, ValueError) as exc:
                logger.debug("Live output callback failed for %s: %s", agent, exc)
    if callback is not None and pending:
        try:
            callback(agent, pending.decode(errors="replace"))
        except (RuntimeError, TypeError, ValueError) as exc:
            logger.debug("Live output callback failed for %s: %s", agent, exc)
    return bytes(kept)


async def _write_stdin(proc: asyncio.subprocess.Process, payload: bytes) -> None:
    try:
        proc.stdin.write(payload)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        proc.stdin.close()


def _signal_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # PID reused after the original process exited; nothing more to do.
        pass


async def _terminate_group(proc: asyncio.subprocess.Process) -> None:
    _signal_group(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), TERMINATE_GRACE_SECONDS)
    except asyncio.TimeoutError:
        pass
    # A child may have exited while a descendant still holds inherited pipes.
    _signal_group(proc.pid, signal.SIGKILL)
    await proc.wait()

# Both are loadable, but Ollama shares one memory budget between them, so only one stays
# resident at a time: switching local models unloads whichever one was active before it.
_local_lock = asyncio.Lock()
_active_local: str | None = None


def _ollama_models() -> set[str]:
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3) as r:
            return {m["name"] for m in json.load(r).get("models", [])}
    except (OSError, ValueError):
        return set()


def available(members: list[str]) -> list[str]:
    """Members whose CLI is installed, or whose local model is pulled in a running Ollama."""
    pulled = _ollama_models() if any(m in LOCAL_MODELS for m in members) else set()
    return [m for m in members if (m in DIRECT_CMDS and shutil.which(DIRECT_CMDS[m][0]))
            or LOCAL_MODELS.get(m) in pulled
            or (m == "jules" and bool(os.environ.get("JULES_API_KEY")))]


def _ollama_generate(model: str, prompt: str, timeout: int, keep_alive: int | None = None) -> str:
    body = {"model": model, "prompt": prompt, "stream": False, "think": False}
    if keep_alive is not None:
        body["keep_alive"] = keep_alive
    req = urllib.request.Request(f"{OLLAMA_URL}/api/generate", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r).get("response", "")


async def run_local(agent: str, prompt: str, timeout: int) -> str:
    """One Ollama generate call; thinking off so the reply is just the answer.

    Serialized across all local models: if a different one is currently loaded, it's evicted
    first (keep_alive=0, no prompt) so the two never both sit in memory at once.
    """
    global _active_local
    async with _local_lock:
        if _active_local is not None and _active_local != agent:
            try:
                await asyncio.to_thread(_ollama_generate, LOCAL_MODELS[_active_local], "", 10, keep_alive=0)
            except (OSError, ValueError):
                pass  # best-effort: Ollama frees it on its own keep_alive timeout regardless
        try:
            result = await asyncio.to_thread(_ollama_generate, LOCAL_MODELS[agent], prompt, timeout)
        except (OSError, ValueError) as e:
            raise RuntimeError(f"{agent} (Ollama {LOCAL_MODELS[agent]}) failed: {e}") from e
        _active_local = agent
        return result


class DirectBackend:
    def __init__(
        self,
        cwd: str,
        timeout: int = 1800,
        stream_callback: Callable[[str, str], None] | None = None,
    ):
        self.cwd = cwd
        self.timeout = timeout
        self.stream_callback = stream_callback

    async def run(self, agent: str, prompt: str, cwd: str | None = None,
                  schema: dict | None = None) -> str:
        if agent == "jules":
            from .jules import run as run_jules
            return await run_jules(prompt, cwd or self.cwd)
        if agent in LOCAL_MODELS:
            return await run_local(agent, prompt, self.timeout)
        with tempfile.TemporaryDirectory() as tmp:
            outfile = os.path.join(tmp, "last.txt")
            argv = [a.replace("{outfile}", outfile).replace("{prompt}", prompt) for a in DIRECT_CMDS[agent]]
            if schema is not None and agent == "claude":
                argv.extend(["--json-schema", json.dumps(schema, separators=(",", ":"))])
            elif schema is not None and agent == "agy":
                argv.extend(["--json-schema", json.dumps(schema, separators=(",", ":"))])
            elif schema is not None and agent == "codex":
                schemafile = os.path.join(tmp, "schema.json")
                with open(schemafile, "w") as f:
                    json.dump(schema, f)
                argv.extend(["--output-schema", schemafile])
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd or self.cwd, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
            payload = (b"" if agent == "kimi" else
                       (json.dumps({"event": "user", "message": {"content": prompt}}) + "\n").encode()
                       if agent == "agy" else prompt.encode())
            stdin_task = asyncio.create_task(_write_stdin(proc, payload))
            stdout_task = asyncio.create_task(
                _read_stream(proc.stdout, agent, self.stream_callback)
            )
            stderr_task = asyncio.create_task(_read_capped(proc.stderr))
            try:
                await asyncio.wait_for(asyncio.gather(proc.wait(), stdin_task, stdout_task, stderr_task),
                                       self.timeout)
            except asyncio.CancelledError:
                await _terminate_group(proc)
                await asyncio.gather(stdin_task, stdout_task, stderr_task, return_exceptions=True)
                raise
            except asyncio.TimeoutError:
                await _terminate_group(proc)
                await asyncio.gather(stdin_task, stdout_task, stderr_task, return_exceptions=True)
                raise RuntimeError(f"{agent} timed out after {self.timeout}s")
            out, err = stdout_task.result(), stderr_task.result()
            if proc.returncode != 0:
                detail = err.decode(errors="replace").strip() or out.decode(errors="replace").strip()
                raise RuntimeError(f"{agent} exited {proc.returncode}: {detail[-500:]}")
            if os.path.exists(outfile):  # codex writes its final message here; stdout is its log
                with open(outfile) as f:
                    return f.read()
            if agent == "agy":
                events = []
                for line in out.decode(errors="replace").splitlines():
                    try:  # agy may print warnings between stream-json events
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
                result = next((e["result"]["response"] for e in reversed(events)
                               if isinstance(e, dict) and e.get("event") == "result"), None)
                if result is None:
                    raise RuntimeError("agy stream did not contain a result")
                return result
            if agent == "kimi":
                events = []
                for line in out.decode(errors="replace").splitlines():
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
                result = next((e["content"] for e in reversed(events)
                               if isinstance(e, dict) and e.get("role") == "assistant"), None)
                if result is None:
                    raise RuntimeError("kimi stream did not contain an assistant reply")
                return result
            return out.decode(errors="replace")


# Tools hcom runs as one agent each. OpenCode members are not here: each gets its own pane, started
# on its own model (`opencode mini --model`).
HCOM_TOOLS = {"claude": "claude", "agy": "antigravity", "codex": "codex",
              "copilot": "copilot", "jules": "jules", "kimi": "kimi"}
HCOM_MEMBERS = {"claude": "claude", "antigravity": "agy", "gemini": "agy", "codex": "codex",
                "copilot": "copilot", "jules": "jules", "kimi": "kimi"}
# Providers whose free tier allows only one request at a time.
ONE_AT_A_TIME = ("zai-free",)
ROLL_CALL_SECONDS = 90


def _is_opencode(member: str) -> bool:
    model = REGISTRY.models.get(member)
    return bool(model and model.cli == "opencode" and model.model)


def _pane_terminal() -> list[str]:
    """Where OpenCode panes open: HEXMIND_HCOM_TERMINAL, else a split of the current tmux window,
    else a detached tmux session (`tmux attach`), else no terminal at all."""
    name = os.environ.get("HEXMIND_HCOM_TERMINAL", "")
    if not name and shutil.which("tmux"):
        name = "tmux-split" if os.environ.get("TMUX") else "tmux"
    return ["--terminal", name] if name and name != "headless" else ["--headless"]


def _opencode_replies(session_id: str) -> list[dict]:
    """OpenCode's own record of the assistant turns in a session: model, finish and error."""
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    path = Path(data) / "opencode" / "opencode.db"
    if not session_id or not path.is_file():
        return []
    try:
        with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            rows = db.execute("select data from session_message where session_id=? and type='assistant' "
                              "order by rowid", (session_id,)).fetchall()
        return [json.loads(row[0]) for row in rows]
    except (sqlite3.Error, ValueError) as exc:
        logger.debug("cannot read the OpenCode session record: %s", exc)
        return []


def _opencode_answer(session_id: str, thread: str) -> tuple[str, str] | None:
    """(text, error) of the turn that answered the request carrying `thread`, once the session has
    gone idle. None while the turn is still running."""
    data = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    path = Path(data) / "opencode" / "opencode.db"
    if not session_id or not path.is_file():
        return None
    try:
        with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)) as db:
            rows = db.execute("select id, type, data from session_message where session_id=? "
                              "order by rowid", (session_id,)).fetchall()
            start = next((i for i, r in enumerate(rows) if r[1] == "user" and thread in r[2]), None)
            if start is None:
                return None
            after = rows[start + 1:]
            end = next((i for i, r in enumerate(after) if r[1] == "idle"), None)
            if end is None:
                return None
            turns = [r for r in after[:end] if r[1] == "assistant"]
            error = _reply_error([json.loads(r[2]) for r in turns])
            for message_id, _, _ in reversed(turns):
                parts = db.execute("select data from session_part where message_id=? and type='text' "
                                   "order by ordinal", (message_id,)).fetchall()
                text = "".join(json.loads(p[0]).get("text", "") for p in parts).strip()
                if text:
                    return text, error
            return "", error
    except (sqlite3.Error, ValueError) as exc:
        logger.debug("cannot read the OpenCode session record: %s", exc)
        return None


def _reply_error(replies: list[dict]) -> str:
    """The last turn's error message, or '' -- a turn that failed and was then retried is fine."""
    error = replies[-1].get("error") if replies else None
    return str(error.get("message") or error.get("type")) if isinstance(error, dict) else ""


class HcomBackend:
    """Persistent hcom agents, with each request isolated in its own thread."""

    def __init__(self, cwd: str, timeout: int = 1800):
        self.cwd = os.path.abspath(cwd)
        self.timeout = timeout
        self.tag = "hexmind-" + hashlib.sha256(self.cwd.encode()).hexdigest()[:10]
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._launched: set[tuple[str, str]] = set()

    async def _command(self, *args: str, cwd: str | None = None, timeout: int | None = None,
                       accepted_returncodes: tuple[int, ...] = (0,)) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("HCOM") or k == "HCOM_DIR"}
        proc = await asyncio.create_subprocess_exec(
            "hcom", *args, cwd=cwd or self.cwd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
            start_new_session=True)
        stdout_task = asyncio.create_task(_read_capped(proc.stdout))
        stderr_task = asyncio.create_task(_read_capped(proc.stderr))
        try:
            await asyncio.wait_for(asyncio.gather(proc.wait(), stdout_task, stderr_task),
                                   timeout or self.timeout)
        except asyncio.TimeoutError:
            await _terminate_group(proc)
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            raise RuntimeError(f"hcom {' '.join(args[:2])} timed out")
        out, err = stdout_task.result(), stderr_task.result()
        if proc.returncode not in accepted_returncodes:
            detail = err.decode(errors="replace").strip() or out.decode(errors="replace").strip()
            raise RuntimeError(f"hcom {' '.join(args[:2])} exited {proc.returncode}: {detail[-500:]}")
        return out.decode(errors="replace").strip()

    async def _agents(self) -> list[dict]:
        try:
            agents = json.loads(await self._command("list", "--json"))
        except json.JSONDecodeError as e:
            raise RuntimeError("hcom list --json returned invalid JSON") from e
        if not isinstance(agents, list):
            raise RuntimeError("hcom list --json did not return an array")
        return [a for a in agents if isinstance(a, dict)]

    @staticmethod
    def supports(member: str) -> bool:
        return member in HCOM_TOOLS or _is_opencode(member)

    def _tag(self, member: str) -> str:
        """One tag per OpenCode member, so each model keeps its own pane."""
        if not _is_opencode(member):
            return self.tag
        return f"{self.tag}-{hashlib.sha256(member.encode()).hexdigest()[:8]}"

    async def members(self) -> list[str]:
        """Model aliases represented by currently running hcom agents."""
        agents = await self._agents()
        found = {HCOM_MEMBERS[a.get("tool", "").lower()] for a in agents
                 if a.get("tool", "").lower() in HCOM_MEMBERS}
        members = [m for m in HCOM_TOOLS if m in found]
        tags = {a.get("tag") for a in agents}
        members += [m for m in REGISTRY.models if _is_opencode(m) and self._tag(m) in tags]
        if os.environ.get("JULES_API_KEY") and "jules" not in members:
            members.append("jules")
        return members

    async def _agent(self, member: str, cwd: str) -> dict:
        if not self.supports(member):
            raise ValueError(f"hcom cannot drive '{member}'. Run with --backend direct to use it.")
        cwd = os.path.abspath(cwd)
        lock = self._locks.setdefault((member, cwd), asyncio.Lock())
        async with lock:
            pane = _is_opencode(member)
            tool = "opencode" if pane else HCOM_TOOLS[member]
            tag = self._tag(member)

            def matching(agents: list[dict]) -> list[dict]:
                return [a for a in agents if a.get("tag") == tag and a.get("tool") == tool
                        and os.path.abspath(a.get("directory", "")) == cwd]

            launched = not matching(await self._agents())
            if launched:
                if pane:
                    # Record before the launch so a cancel between launch and first listing
                    # still lets close() find and kill the pane.
                    self._launched.add((tag, cwd))
                # --go: without it hcom only previews a launch asked for from inside an AI tool
                await self._command(
                    "1", tool, *(_pane_terminal() if pane else ["--headless"]), "--go",
                    "--tag", tag, "--dir", cwd, "--hcom-system-prompt",
                    f"You are the persistent {member} agent in a Hexmind team. "
                    "Respond to each incoming Hexmind request with its result.",
                    *(["mini", "--model", REGISTRY.models[member].model] if pane else []),
                    timeout=min(self.timeout, ROLL_CALL_SECONDS), accepted_returncodes=(0, 2))

            deadline = asyncio.get_running_loop().time() + min(self.timeout, ROLL_CALL_SECONDS)
            agent = None
            greeted = False
            while asyncio.get_running_loop().time() < deadline:
                agents = matching(await self._agents())
                if agents:
                    agent = agents[-1]
                    name = agent.get("name", member)
                    status = agent.get("status")
                    if pane and status == "blocked" and agent.get("status_context") == "launch_blocked":
                        # OpenCode registers on its first message, so send it one.
                        if not greeted:
                            await self._command("term", "inject", name, "hi", "--enter", timeout=10)
                            greeted = True
                    elif status == "blocked" and not pane:
                        message = (
                            f"{member} agent {name} is waiting for approval (usually the folder-trust prompt in a "
                            f"folder that the CLI has never opened). Open it once yourself: "
                            f"`cd {shlex.quote(cwd)} && {member}` and accept, then retry. "
                            f"To look at the prompt: `hcom term {name}`.")
                        try:
                            await self._command("kill", name, timeout=10)
                        except RuntimeError as e:
                            raise RuntimeError(f"{message} Stopping the blocked agent also failed: {e}") from e
                        raise RuntimeError(message)
                    elif status in {"listening", "active"}:
                        if greeted:
                            await self._roll_call(member, agent, deadline)
                        return agent
                await asyncio.sleep(0.25)
            if agent:
                raise RuntimeError(f"hcom {member} agent {agent.get('name')} did not become ready "
                                   f"(status: {agent.get('status', 'unknown')})")
            raise RuntimeError(f"hcom did not start a {member} agent for {cwd}")

    async def _roll_call(self, member: str, agent: dict, deadline: float) -> None:
        """Check the answer to `hi`: the right model, and no error. The record is asked rather than
        the model, which can misname itself."""
        want = REGISTRY.models[member].model
        while asyncio.get_running_loop().time() < deadline:
            replies = _opencode_replies(agent.get("session_id", ""))
            if replies and (replies[-1].get("finish") or replies[-1].get("error")):
                ran = replies[-1].get("model") or {}
                got = f"{ran.get('providerID')}/{ran.get('id')}"
                problem = _reply_error(replies) or (f"answered as {got}, not {want}" if got != want else "")
                if not problem:
                    return
                await self._command("kill", agent["name"], timeout=10)
                raise RuntimeError(f"{member} failed its roll call: {problem}")
            await asyncio.sleep(0.5)
        logger.warning("%s: no session record to check its model against", member)

    async def _wait_for_reply(self, member: str, agent: dict, thread: str) -> str:
        """Wait for the pane's turn to finish and take its answer from OpenCode's own record, so
        the model never has to run a command to reply."""
        deadline = asyncio.get_running_loop().time() + self.timeout
        while asyncio.get_running_loop().time() < deadline:
            answer = _opencode_answer(agent.get("session_id", ""), thread)
            if answer:
                text, error = answer
                if error or not text:
                    raise RuntimeError(f"{member}: {error or 'ended its turn without an answer'}")
                return json.dumps({"data": {"text": text}})
            await asyncio.sleep(1)
        raise RuntimeError(f"{member} did not reply within {self.timeout}s")

    async def _ask(self, member: str, prompt: str, cwd: str) -> str:
        agent = await self._agent(member, cwd)
        thread = f"{self.tag}-{uuid.uuid4().hex[:16]}"  # hcom caps names at 64 characters
        pane = _is_opencode(member)
        if pane:  # hcom's bootstrap asks agents to answer with `hcom send`; free models fumble that
            prompt += f"\n\nAnswer here in plain text. Do not use hcom to reply. (ref {thread})"
        await self._command("send", f"@{agent['name']}", "--intent", "inform" if pane else "request",
                            "--thread", thread, "--from", "hexmind", "--", prompt)
        if pane:
            return await self._wait_for_reply(member, agent, thread)
        return await self._command("events", "--wait", str(max(1, self.timeout)), "--type", "message",
                                   "--from", agent.get("base_name", agent["name"]), "--thread", thread,
                                   timeout=self.timeout + 5)

    async def close(self) -> None:
        """Kill only the OpenCode panes this instance launched. Safe to call twice."""
        launched, self._launched = self._launched, set()
        if not launched:
            return
        try:
            agents = await self._agents()
        except Exception as exc:  # a failed listing must not raise
            logger.debug("could not list hcom agents to close panes: %s", exc)
            return
        names = [
            a["name"] for a in agents
            if str(a.get("tool", "")).lower() == "opencode"
            and (a.get("tag"), os.path.abspath(str(a.get("directory") or ""))) in launched
            and a.get("name")
        ]
        if not names:
            return
        results = await asyncio.gather(
            *(self._command("kill", name, timeout=10) for name in names),
            return_exceptions=True,
        )
        for name, result in zip(names, results):
            if isinstance(result, Exception):
                logger.debug("could not stop hcom pane %s: %s", name, result)

    async def run(self, agent: str, prompt: str, cwd: str | None = None,
                  schema: dict | None = None) -> str:
        if agent == "jules":
            from .jules import run as run_jules
            return await run_jules(prompt, cwd or self.cwd)
        if agent in LOCAL_MODELS:  # local models are not hcom agents; call Ollama directly
            return await run_local(agent, prompt, self.timeout)
        model = REGISTRY.models.get(agent)
        provider = model.model.partition("/")[0] if _is_opencode(agent) else ""
        key = ("provider", provider) if provider in ONE_AT_A_TIME else None
        async with self._locks.setdefault(key, asyncio.Lock()) if key else contextlib.nullcontext():
            raw = await self._ask(agent, prompt, cwd or self.cwd)
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError("hcom events returned invalid JSON") from e
        if isinstance(event, dict) and event.get("timed_out") is True:
            raise RuntimeError(f"{agent} did not reply within {self.timeout}s")
        text = event.get("data", {}).get("text") if isinstance(event, dict) else None
        if not isinstance(text, str):
            raise RuntimeError("hcom event did not contain a message")
        return text

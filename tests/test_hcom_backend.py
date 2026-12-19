import asyncio
import json
import os
import sqlite3

import pytest

from hexmind.backends import HcomBackend


class FakeStream:
    def __init__(self, data):
        self.data = data

    async def read(self, size):
        data, self.data = self.data[:size], self.data[size:]
        return data


class FakeProcess:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout.encode()
        self.stderr = stderr.encode()
        self.returncode = returncode
        self.stdout = FakeStream(self.stdout)
        self.stderr = FakeStream(self.stderr)

    async def communicate(self):
        return self.stdout, self.stderr

    async def wait(self):
        return self.returncode

    def kill(self):
        self.returncode = -9


class FakeHcom:
    def __init__(self):
        self.calls = []
        self.agents = []
        self.replies = iter(["first result", "second result"])
        self.launch_list_calls = 0
        self.envs = []
        self.timed_out = False

    async def create_process(self, *args, **kwargs):
        assert args[0] == "hcom"
        command = list(args[1:])
        self.calls.append(command)
        self.envs.append(kwargs.get("env"))
        if command[:2] == ["list", "--json"]:
            if any(a.get("status") == "launching" for a in self.agents):
                if self.launch_list_calls >= 2:
                    for agent in self.agents:
                        if agent.get("status") == "launching":
                            agent["status"] = "listening"
                self.launch_list_calls += 1
            out = json.dumps(self.agents)
        elif command[0] == "1":
            tool = command[1]
            directory = command[command.index("--dir") + 1]
            tag = command[command.index("--tag") + 1]
            member = {"claude": "claude", "antigravity": "agy", "codex": "codex"}[tool]
            self.agents.append({"name": f"hexmind-{member}", "base_name": member,
                                "tool": tool, "tag": tag,
                                "directory": directory, "status": "launching"})
            out = "Still launching after 10.0s"
            return FakeProcess(out, returncode=2)
        elif command[0] == "send":
            assert any(a.get("status") in {"listening", "active"} for a in self.agents)
            out = "sent"
        elif command[0] == "events":
            out = json.dumps({"timed_out": True} if self.timed_out else
                             {"data": {"text": next(self.replies)}})
        elif command[0] == "kill":
            self.agents = [a for a in self.agents if a.get("name") != command[1]]
            out = "killed"
        else:
            raise AssertionError(command)
        return FakeProcess(out)


def test_members_maps_hcom_tools_to_hexmind_aliases(monkeypatch, tmp_path):
    monkeypatch.delenv("JULES_API_KEY", raising=False)
    hcom = FakeHcom()
    hcom.agents = [
        {"tool": "claude"}, {"tool": "antigravity"}, {"tool": "codex"}, {"tool": "other"},
    ]
    monkeypatch.setattr(asyncio, "create_subprocess_exec", hcom.create_process)

    assert asyncio.run(HcomBackend(str(tmp_path)).members()) == ["claude", "agy", "codex"]


def test_run_waits_for_readiness_and_reuses_agent_with_isolated_threads(monkeypatch, tmp_path, capsys):
    hcom = FakeHcom()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", hcom.create_process)
    backend = HcomBackend(str(tmp_path))

    assert asyncio.run(backend.run("agy", "first prompt")) == "first result"
    assert asyncio.run(backend.run("agy", "second prompt")) == "second result"

    launches = [call for call in hcom.calls if call[0] == "1"]
    sends = [call for call in hcom.calls if call[0] == "send"]
    waits = [call for call in hcom.calls if call[0] == "events"]
    assert len(launches) == 1
    assert launches[0][1] == "antigravity"
    assert launches[0][launches[0].index("--dir") + 1] == str(tmp_path)
    assert len(sends) == len(waits) == 2
    threads = [call[call.index("--thread") + 1] for call in sends]
    assert threads[0] != threads[1]
    assert all(call[call.index("--thread") + 1] == thread
               for call, thread in zip(waits, threads))
    assert all(call[call.index("--from") + 1] == "agy" for call in waits)
    assert all(call[1] == "@hexmind-agy" for call in sends)
    assert capsys.readouterr().out == ""  # launch progress is captured, never shown as a model reply


def test_blocked_agent_reports_approval_instructions_without_sending(monkeypatch, tmp_path):
    hcom = FakeHcom()
    backend = HcomBackend(str(tmp_path))
    hcom.agents = [{"name": "hexmind-claude", "tool": "claude", "tag": backend.tag,
                    "directory": str(tmp_path), "status": "blocked"}]
    monkeypatch.setattr(asyncio, "create_subprocess_exec", hcom.create_process)

    with pytest.raises(RuntimeError, match="waiting for approval") as err:
        asyncio.run(backend.run("claude", "first prompt"))

    message = str(err.value)
    assert "usually the folder-trust prompt in a folder that the CLI has never opened" in message
    assert f"cd {tmp_path} && claude" in message
    assert "then retry" in message
    assert "hcom term hexmind-claude" in message
    assert "term inject" not in message
    assert [call for call in hcom.calls if call[0] == "kill"] == [["kill", "hexmind-claude"]]
    assert not any(call[0] == "send" for call in hcom.calls)


def test_commands_strip_hcom_identity_environment_but_keep_hcom_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("HCOM_INSTANCE_NAME", "caller-agent")
    monkeypatch.setenv("HCOM_PROCESS_ID", "caller-process")
    monkeypatch.setenv("HCOM_LAUNCHED", "1")
    monkeypatch.setenv("HCOM_DIR", "/tmp/hcom-data")
    hcom = FakeHcom()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", hcom.create_process)

    asyncio.run(HcomBackend(str(tmp_path)).run("agy", "prompt"))

    expected = {k: v for k, v in os.environ.items() if not k.startswith("HCOM") or k == "HCOM_DIR"}
    assert hcom.envs and all(env == expected for env in hcom.envs)
    assert all("HCOM_INSTANCE_NAME" not in env and "HCOM_PROCESS_ID" not in env for env in hcom.envs)
    assert all(env["HCOM_DIR"] == "/tmp/hcom-data" for env in hcom.envs)


def test_timed_out_events_raise_member_timeout(monkeypatch, tmp_path):
    hcom = FakeHcom()
    hcom.timed_out = True
    monkeypatch.setattr(asyncio, "create_subprocess_exec", hcom.create_process)

    with pytest.raises(RuntimeError, match="agy did not reply within 3s"):
        asyncio.run(HcomBackend(str(tmp_path), timeout=3).run("agy", "prompt"))


# --- one pane per OpenCode model -----------------------------------------------------------------

MEMBER = "big-pickle"  # from the fixture registry: opencode/big-pickle


class FakePane:
    """hcom and OpenCode's session record, for one pane that registers only after `hi`."""

    def __init__(self, data_home, ran="opencode/big-pickle", error=None, fail_request=None, ready=True,
                 block_launch=False):
        self.calls, self.agents = [], []
        self.ran, self.error, self.fail_request, self.ready = ran, error, fail_request, ready
        self.block_launch = block_launch
        self.launch_entered = asyncio.Event()
        (data_home / "opencode").mkdir(parents=True)
        self.db = data_home / "opencode" / "opencode.db"
        with sqlite3.connect(self.db) as db:
            db.execute("create table session_message (id, session_id, type, data)")
            db.execute("create table session_part (message_id, type, ordinal, data)")

    def record(self, ran, error, asked="hi", text="PONG"):
        provider, _, model = ran.partition("/")
        data = {"model": {"providerID": provider, "id": model}, "finish": "error" if error else "stop"}
        if error:
            data["error"] = {"message": error}
        with sqlite3.connect(self.db) as db:
            n = db.execute("select count(*) from session_message").fetchone()[0]
            for kind, body in (("user", {"text": asked}), ("assistant", data), ("idle", {})):
                n += 1
                db.execute("insert into session_message values (?,'ses_1',?,?)", (f"m{n}", kind, json.dumps(body)))
                if kind == "assistant":
                    db.execute("insert into session_part values (?,'text',0,?)",
                               (f"m{n}", json.dumps({"text": text})))

    async def create_process(self, *args, **kwargs):
        command = list(args[1:])
        self.calls.append(command)
        out = ""
        if command[:2] == ["list", "--json"]:
            out = json.dumps(self.agents)
        elif command[0] == "1":
            self.agents.append({"name": "t-luna", "base_name": "luna", "tool": "opencode",
                                "tag": command[command.index("--tag") + 1], "session_id": "ses_1",
                                "directory": command[command.index("--dir") + 1],
                                "status": "blocked" if self.ready else "launching",
                                "status_context": "launch_blocked" if self.ready else ""})
            if self.block_launch:
                self.launch_entered.set()
                await asyncio.Event().wait()
        elif command[:2] == ["term", "inject"]:
            for agent in self.agents:
                if agent.get("name") == command[2]:
                    agent.update(status="listening", status_context="")
            self.record(self.ran, self.error)
        elif command[0] == "send":
            self.record(self.ran, self.fail_request, asked=command[-1])
        elif command[0] == "kill":
            self.agents = [a for a in self.agents if a.get("name") != command[1]]
        return FakeProcess(out)


def _pane(monkeypatch, tmp_path, **kw):
    pane = FakePane(tmp_path / "data", **kw)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("HEXMIND_HCOM_TERMINAL", "tmux")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", pane.create_process)
    return pane


def test_opencode_member_gets_its_own_pane_on_its_model(monkeypatch, tmp_path):
    pane = _pane(monkeypatch, tmp_path)
    backend = HcomBackend(str(tmp_path))

    assert asyncio.run(backend.run(MEMBER, "ping")) == "PONG"
    assert asyncio.run(backend.run(MEMBER, "ping again")) == "PONG"

    launches = [c for c in pane.calls if c[0] == "1"]
    assert len(launches) == 1
    assert launches[0][-3:] == ["mini", "--model", "opencode/big-pickle"]
    assert "--go" in launches[0] and launches[0][launches[0].index("--terminal") + 1] == "tmux"
    assert launches[0][launches[0].index("--tag") + 1] != backend.tag
    assert [c for c in pane.calls if c[0] == "term"] == [["term", "inject", "t-luna", "hi", "--enter"]]
    send = next(c for c in pane.calls if c[0] == "send")
    assert "Do not use hcom to reply" in send[-1] and send[send.index("--intent") + 1] == "inform"
    assert not any(c[0] == "events" for c in pane.calls)
    assert len(send[send.index("--thread") + 1]) <= 64


@pytest.mark.parametrize("kw, message", [
    ({"error": "Free usage limit reached."}, "Free usage limit reached"),
    ({"ran": "opencode/other"}, "answered as opencode/other"),
])
def test_a_pane_that_fails_roll_call_is_stopped_and_gets_no_work(monkeypatch, tmp_path, kw, message):
    pane = _pane(monkeypatch, tmp_path, **kw)

    with pytest.raises(RuntimeError, match=message):
        asyncio.run(HcomBackend(str(tmp_path)).run(MEMBER, "ping"))

    assert any(c[0] == "kill" for c in pane.calls)
    assert not any(c[0] == "send" for c in pane.calls)


def test_an_error_during_a_request_fails_at_once(monkeypatch, tmp_path):
    _pane(monkeypatch, tmp_path, fail_request="Free usage limit reached.")

    with pytest.raises(RuntimeError, match="Free usage limit reached"):
        asyncio.run(HcomBackend(str(tmp_path), timeout=30).run(MEMBER, "ping"))


def test_every_opencode_member_is_supported():
    assert all(HcomBackend.supports(m) for m in ("big-pickle", "nemotron-lightning", "longcat-preview"))
    assert not HcomBackend.supports("qwen")


def test_close_kills_only_panes_this_instance_launched_and_is_idempotent(monkeypatch, tmp_path):
    pane = _pane(monkeypatch, tmp_path)
    pane.agents.append({"name": "other-tag", "base_name": "other", "tool": "opencode", "tag": "other",
                        "session_id": "ses_x", "directory": str(tmp_path), "status": "listening"})
    first = HcomBackend(str(tmp_path))
    assert asyncio.run(first.run(MEMBER, "ping")) == "PONG"
    second = HcomBackend(str(tmp_path))
    assert asyncio.run(second.run(MEMBER, "ping again")) == "PONG"

    asyncio.run(second.close())  # reused the pane, did not launch it
    assert not [c for c in pane.calls if c[0] == "kill"]

    asyncio.run(first.close())
    asyncio.run(first.close())
    assert [c for c in pane.calls if c[0] == "kill"] == [["kill", "t-luna"]]
    assert any(a.get("name") == "other-tag" for a in pane.agents)


def test_a_pane_that_never_becomes_ready_is_still_closed(monkeypatch, tmp_path):
    pane = _pane(monkeypatch, tmp_path, ready=False)
    backend = HcomBackend(str(tmp_path), timeout=0.5)

    with pytest.raises(RuntimeError, match="did not become ready"):
        asyncio.run(backend.run(MEMBER, "ping"))

    asyncio.run(backend.close())
    assert ["kill", "t-luna"] in pane.calls


def test_close_leaves_headless_agents_running(monkeypatch, tmp_path):
    hcom = FakeHcom()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", hcom.create_process)
    backend = HcomBackend(str(tmp_path))
    assert asyncio.run(backend.run("agy", "prompt")) == "first result"

    asyncio.run(backend.close())
    assert not any(c[0] == "kill" for c in hcom.calls)


def test_one_failed_kill_does_not_stop_the_others_or_raise(monkeypatch, tmp_path):
    backend = HcomBackend(str(tmp_path))
    tag = backend._tag(MEMBER)
    backend._launched.update({(tag, backend.cwd), ("other", backend.cwd)})
    calls = []

    async def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("list", "--json"):
            return json.dumps([
                {"name": "pane-a", "tool": "opencode", "tag": tag, "directory": backend.cwd},
                {"name": "pane-b", "tool": "opencode", "tag": "other", "directory": backend.cwd},
            ])
        if args[1] == "pane-a":
            raise RuntimeError("pane-a is gone")
        return "killed"

    monkeypatch.setattr(backend, "_command", command)
    asyncio.run(backend.close())
    asyncio.run(backend.close())
    kills = [c for c in calls if c[0] == "kill"]
    assert sorted(kills) == [("kill", "pane-a"), ("kill", "pane-b")]


def test_a_failed_listing_does_not_raise(monkeypatch, tmp_path):
    backend = HcomBackend(str(tmp_path))
    backend._launched.add((backend._tag(MEMBER), backend.cwd))

    async def command(*args, **kwargs):
        raise RuntimeError("hcom list failed")

    monkeypatch.setattr(backend, "_command", command)
    asyncio.run(backend.close())


def test_close_kills_a_pane_when_the_launch_is_cancelled_after_it_exists(monkeypatch, tmp_path):
    pane = _pane(monkeypatch, tmp_path, block_launch=True)
    backend = HcomBackend(str(tmp_path))

    async def run_then_cancel():
        task = asyncio.create_task(backend.run(MEMBER, "ping"))
        await pane.launch_entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await backend.close()

    asyncio.run(run_then_cancel())
    assert ["kill", "t-luna"] in pane.calls

from unittest.mock import patch, MagicMock

import pytest

from unrealhub.config import ProjectConfig
from unrealhub.state import StateStore
from unrealhub.ue_client import UEMCPClient


class TestGetClient:
    def test_returns_none_no_active(self, tmp_home):
        from unrealhub import server
        old_state = server._state
        old_clients = server._clients.copy()
        try:
            server._state = StateStore()
            server._clients.clear()

            result = server.get_client(None)
            assert result is None
        finally:
            server._state = old_state
            server._clients = old_clients

    def test_returns_none_offline(self, tmp_home):
        from unrealhub import server
        old_state = server._state
        old_clients = server._clients.copy()
        try:
            store = StateStore()
            store.upsert(port=8422, project_path="G:/Proj/A.uproject", status="offline")
            server._state = store
            server._clients.clear()

            client = server.get_client(None)
            assert client is None
        finally:
            server._state = old_state
            server._clients = old_clients

    def test_returns_client_online(self, tmp_home):
        from unrealhub import server
        old_state = server._state
        old_clients = server._clients.copy()
        try:
            store = StateStore()
            store.upsert(
                port=8422, project_path="G:/Proj/A.uproject", pid=1234
            )
            server._state = store
            server._clients.clear()

            client = server.get_client(None)
            assert client is not None
            assert isinstance(client, UEMCPClient)
            assert client.url == "http://localhost:8422/mcp"
        finally:
            server._state = old_state
            server._clients = old_clients

    def test_returns_cached_client(self, tmp_home):
        from unrealhub import server
        old_state = server._state
        old_clients = server._clients.copy()
        try:
            store = StateStore()
            store.upsert(
                port=8422, project_path="G:/Proj/A.uproject", pid=1234
            )
            server._state = store
            server._clients.clear()

            c1 = server.get_client(None)
            c2 = server.get_client(None)
            assert c1 is c2
        finally:
            server._state = old_state
            server._clients = old_clients

    def test_returns_none_unknown_id(self, tmp_home):
        from unrealhub import server
        old_state = server._state
        old_config = server._config
        old_clients = server._clients.copy()
        try:
            server._state = StateStore()
            server._config = ProjectConfig()
            server._clients.clear()

            assert server.get_client("ue999") is None
        finally:
            server._state = old_state
            server._config = old_config
            server._clients = old_clients

    def test_prefers_active_project_when_same_port_was_reused(self, tmp_home):
        from unrealhub import server
        old_state = server._state
        old_config = server._config
        old_clients = server._clients.copy()
        try:
            store = StateStore()
            store.upsert(
                port=8422,
                project_path="G:/Proj/OldProject.uproject",
                url="http://127.0.0.1:8422/mcp",
                pid=1234,
                status="online",
            )

            config = ProjectConfig()
            config.save_project(
                "OldProject",
                "G:/Proj/OldProject.uproject",
                "G:/UE",
                port=8422,
            )
            config.save_project(
                "NewProject",
                "G:/Proj/NewProject.uproject",
                "G:/UE",
                port=8422,
            )
            assert config.set_active_project("NewProject")

            server._state = store
            server._config = config
            server._clients.clear()

            client = server.get_client(None)

            assert client is not None
            rebound = store.get_instance("NewProject:8422")
            assert rebound is not None
            assert rebound.status == "online"
            assert rebound.pid == 1234
            assert store.get_active_instance().key == "NewProject:8422"
            assert client.url == "http://127.0.0.1:8422/mcp"
        finally:
            server._state = old_state
            server._config = old_config
            server._clients = old_clients


class TestCreateHubMcp:
    def test_creates_mcp(self):
        from unrealhub.server import create_hub_mcp
        mcp = create_hub_mcp()
        assert mcp is not None
        assert mcp.name == "UnrealMCPHub"


def test_selected_editor_keeps_its_own_catalog_and_rebinds_after_restart(tmp_home, monkeypatch):
    from unrealhub import server

    state = StateStore()
    config = ProjectConfig()
    config.save_project("Remote", "G:/Proj/Remote.uproject", "G:/UE", port=8422)
    config.save_project("Native", "G:/Proj/Native.uproject", "G:/UE", port=8000,
                        mcp_mode="native", python_tool="project.Tools.python")
    state.upsert(8422, "G:/Proj/Remote.uproject", pid=10)
    native = state.upsert(8000, "G:/Proj/Native.uproject", pid=20)
    monkeypatch.setattr(server, "_state", state)
    monkeypatch.setattr(server, "_config", config)
    monkeypatch.setattr(server, "_clients", {})

    _, remote_client = server.get_editor_connection()
    assert state.set_active(native.key)
    selected, native_client = server.get_editor_connection()
    assert selected.key == native.key
    assert remote_client.catalog is not native_client.catalog
    assert native_client.python_tool == ("project.Tools.python", "script")

    state.upsert(8000, "G:/Proj/Native.uproject", url="http://127.0.0.1:8000/mcp", pid=21)
    _, restarted_client = server.get_editor_connection()
    assert restarted_client.catalog is not native_client.catalog
    assert restarted_client.editor_pid == 21
    assert restarted_client.url == "http://127.0.0.1:8000/mcp"

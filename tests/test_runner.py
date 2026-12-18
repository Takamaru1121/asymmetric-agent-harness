import pytest
from unittest.mock import mock_open, patch
from fastapi.testclient import TestClient

from runner import app

client = TestClient(app)


def test_list_tools():
    response = client.get("/v1/tools")
    assert response.status_code == 200
    data = response.json()
    assert data["sandbox_mode"] == "read_only_isolated"
    assert len(data["tools"]) == 3
    
    tools_dict = {t["name"]: t for t in data["tools"]}
    assert tools_dict["system_status"]["risk_level"] == "low"
    assert tools_dict["system_status"]["requires_approval"] is False
    assert tools_dict["write_temp_note"]["risk_level"] == "high"
    assert tools_dict["write_temp_note"]["requires_approval"] is True


def test_execute_tool_unknown_action():
    response = client.post("/execute", json={"action": "unknown_tool", "payload": ""})
    assert response.status_code == 403
    assert "Blocked by Sandbox Policy" in response.json()["detail"]


def test_execute_tool_system_status_success():
    response = client.post("/execute", json={"action": "system_status", "approved": False})
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "executed"
    assert data["risk_level"] == "low"
    assert "Sandbox isolated" in data["output"]


def test_execute_tool_safe_calc_success():
    response = client.post("/execute", json={"action": "safe_calc", "payload": "10 + 20 * 2"})
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "executed"
    assert data["risk_level"] == "low"
    assert data["output"] == "50"


def test_execute_tool_safe_calc_empty_payload():
    response = client.post("/execute", json={"action": "safe_calc", "payload": ""})
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid expression"


def test_execute_tool_safe_calc_invalid_characters():
    response = client.post("/execute", json={"action": "safe_calc", "payload": "import os"})
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid expression"


def test_execute_tool_write_temp_note_high_risk_unapproved():
    response = client.post("/execute", json={"action": "write_temp_note", "payload": "test note", "approved": False})
    assert response.status_code == 409
    assert "Approval Required" in response.json()["detail"]


def test_execute_tool_write_temp_note_high_risk_approved():
    m = mock_open()
    with patch("builtins.open", m):
        response = client.post("/execute", json={"action": "write_temp_note", "payload": "hello tmpfs", "approved": True})
        
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "executed"
    assert data["risk_level"] == "high"
    assert "Written safely to /tmp/agent_note.txt" in data["output"]
    m.assert_called_once_with("/tmp/agent_note.txt", "w", encoding="utf-8")
    m().write.assert_called_once_with("hello tmpfs")


def test_execute_tool_write_temp_note_payload_truncation():
    long_payload = "a" * 300
    m = mock_open()
    with patch("builtins.open", m):
        response = client.post("/execute", json={"action": "write_temp_note", "payload": long_payload, "approved": True})
        
    assert response.status_code == 200
    m().write.assert_called_once_with("a" * 200)

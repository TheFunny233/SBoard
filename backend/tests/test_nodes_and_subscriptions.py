import base64

import pytest
import yaml
from fastapi.testclient import TestClient


def test_import_and_generate_subscriptions(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    link = (
        "vless://11111111-1111-1111-1111-111111111111@example.com:443"
        "?security=reality&type=tcp&sni=example.com&pbk=public-key&sid=abcd"
        "&fp=firefox&spx=%2Frobots.txt"
        "#Tokyo"
    )
    preview = client.post(
        "/api/v1/nodes/import",
        headers=admin_headers,
        json={"mode": "preview", "links": [link], "name_prefix": "SBoard"},
    )
    assert preview.status_code == 200
    assert preview.json()["items"][0]["node"]["protocol"] == "vless"
    assert preview.json()["items"][0]["node"]["name"] == "SBoard - Tokyo"
    assert preview.json()["items"][0]["node"]["flow"] is None
    assert preview.json()["items"][0]["node"]["extra"] == {
        "client_fingerprint": "firefox",
        "spider_x": "/robots.txt",
    }

    imported = client.post(
        "/api/v1/nodes/import",
        headers=admin_headers,
        json={"mode": "commit", "links": [link]},
    )
    assert imported.status_code == 200
    assert imported.json()["created"] == 1

    subscription_response = client.post(
        "/api/v1/subscriptions",
        headers=admin_headers,
        json={"name": "default", "include_all_nodes": True},
    )
    assert subscription_response.status_code == 201
    subscription = subscription_response.json()
    token = subscription["token"]
    listed = client.get("/api/v1/subscriptions", headers=admin_headers)
    assert listed.status_code == 200
    assert listed.json()[0]["token"] == token

    clash = client.get(f"/subscribe/clash/{token}")
    assert clash.status_code == 200
    assert clash.headers["content-disposition"] == (
        "attachment; filename=default; filename*=UTF-8''default"
    )
    document = yaml.safe_load(clash.text)
    assert document["unified-delay"] is True
    assert document["proxies"][0]["type"] == "vless"
    assert "flow" not in document["proxies"][0]
    assert document["proxies"][0]["reality-opts"]["public-key"] == "public-key"
    assert document["proxies"][0]["reality-opts"]["spider-x"] == "/robots.txt"
    assert document["proxy-groups"]
    assert document["rules"]

    v2ray = client.get(f"/subscribe/v2ray/{token}")
    assert v2ray.status_code == 200
    decoded = base64.b64decode(v2ray.text).decode()
    assert decoded.startswith("vless://")
    assert "example.com:443" in decoded
    assert "fp=firefox" in decoded
    assert "spx=%2Frobots.txt" in decoded

    renamed = client.patch(
        f"/api/v1/subscriptions/{subscription['subscription']['id']}",
        headers=admin_headers,
        json={"name": "个人设备"},
    )
    assert renamed.status_code == 200
    renamed_clash = client.get(f"/subscribe/clash/{token}")
    assert renamed_clash.headers["content-disposition"] == (
        "attachment; filename=sboard; filename*=UTF-8''%E4%B8%AA%E4%BA%BA%E8%AE%BE%E5%A4%87"
    )

    cached = client.get(
        f"/subscribe/clash/{token}", headers={"If-None-Match": clash.headers["etag"]}
    )
    assert cached.status_code == 304


def test_subscription_update_interval_is_sent_in_response_headers(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    created = client.post(
        "/api/v1/subscriptions",
        headers=admin_headers,
        json={"name": "scheduled", "config": {"profile_update_interval_hours": 24}},
    )
    assert created.status_code == 201
    data = created.json()
    admin_url = f"/api/v1/subscriptions/{data['subscription']['id']}"
    urls = data["urls"]
    for url in urls.values():
        response = client.get(url)
        assert response.status_code == 200
        assert response.headers["profile-update-interval"] == "24"

    first = client.get(urls["clash"])
    updated = client.patch(
        admin_url, headers=admin_headers, json={"config": {"profile_update_interval_hours": 6}}
    )
    assert updated.status_code == 200
    cached = client.get(urls["clash"], headers={"If-None-Match": first.headers["etag"]})
    assert cached.status_code == 304
    assert cached.headers["profile-update-interval"] == "6"

    cleared = client.patch(
        admin_url, headers=admin_headers, json={"config": {"profile_update_interval_hours": None}}
    )
    assert cleared.status_code == 200
    for url in urls.values():
        assert "profile-update-interval" not in client.get(url).headers


@pytest.mark.parametrize("hours", [True, "24", 1.5, 0, -1, 2_562_048])
def test_subscription_rejects_invalid_update_intervals(
    client: TestClient, admin_headers: dict[str, str], hours: object
) -> None:
    response = client.post(
        "/api/v1/subscriptions",
        headers=admin_headers,
        json={"name": "invalid", "config": {"profile_update_interval_hours": hours}},
    )
    assert response.status_code == 422


def test_import_preserves_explicit_vless_flow(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    link = (
        "vless://11111111-1111-1111-1111-111111111111@example.com:443"
        "?security=reality&type=tcp&flow=xtls-rprx-vision&sni=example.com"
        "&pbk=public-key#Vision"
    )
    preview = client.post(
        "/api/v1/nodes/import",
        headers=admin_headers,
        json={"mode": "preview", "links": [link]},
    )
    assert preview.status_code == 200
    assert preview.json()["items"][0]["node"]["flow"] == "xtls-rprx-vision"


def test_tcp_vision_reality_compatibility_and_legacy_override(
    client: TestClient, admin_headers: dict[str, str], monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("sboard.services.state.external_node_status", lambda _node: "unknown")
    link = (
        "vless://11111111-1111-1111-1111-111111111111@example.com:8443"
        "?encryption=none&flow=xtls-rprx-vision&security=reality&sni=example.com"
        "&fp=chrome&pbk=public-key&sid=9876543210abcdef&type=tcp"
        "&headerType=none&host=example.com&path=%2Fv1%2Fresponses#Vision"
    )
    imported = client.post(
        "/api/v1/nodes/import",
        headers=admin_headers,
        json={"mode": "commit", "links": [link]},
    )
    assert imported.json()["created"] == 1
    node_id = imported.json()["items"][0]["node_id"]
    token = client.post(
        "/api/v1/subscriptions",
        headers=admin_headers,
        json={"name": "Vision"},
    ).json()["token"]

    def proxy():
        return yaml.safe_load(client.get(f"/subscribe/clash/{token}").text)["proxies"][0]

    generated = proxy()
    assert generated["flow"] == "xtls-rprx-vision"
    assert generated["client-fingerprint"] == "chrome"
    assert generated["reality-opts"]["support-x25519mlkem768"] is True
    assert "xhttp-opts" not in generated
    assert "network" not in generated  # TCP is Mihomo's default.
    disabled = client.patch(
        f"/api/v1/nodes/{node_id}",
        headers=admin_headers,
        json={"extra": {"client_fingerprint": "chrome", "reality_support_x25519mlkem768": False}},
    )
    assert disabled.status_code == 200
    assert proxy()["reality-opts"]["support-x25519mlkem768"] is False
    tls_node = client.patch(
        f"/api/v1/nodes/{node_id}",
        headers=admin_headers,
        json={"reality": False, "flow": None},
    )
    assert tls_node.status_code == 200
    assert "reality-opts" not in proxy()


def test_managed_node_uses_agent_status(client: TestClient, admin_headers: dict[str, str]) -> None:
    agent = client.post(
        "/api/v1/agents", headers=admin_headers, json={"name": "managed-host"}
    ).json()
    node = client.post(
        "/api/v1/nodes",
        headers=admin_headers,
        json={
            "source_type": "managed",
            "agent_id": agent["agent"]["id"],
            "name": "managed-vless",
            "address": "node.example.com",
            "port": 443,
            "protocol": "vless",
            "uuid": "11111111-1111-1111-1111-111111111111",
        },
    )
    assert node.status_code == 201
    assert node.json()["online_status"] == "offline"

    blocked_delete = client.delete(f"/api/v1/agents/{agent['agent']['id']}", headers=admin_headers)
    assert blocked_delete.status_code == 409


def test_external_node_reports_tcp_reachability(
    client: TestClient, admin_headers: dict[str, str], monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(
        "sboard.services.state.socket.create_connection", lambda *_args, **_kwargs: _Connection()
    )
    created = client.post(
        "/api/v1/nodes",
        headers=admin_headers,
        json={
            "source_type": "external",
            "name": "reachable",
            "address": "node.example.com",
            "port": 443,
            "protocol": "vless",
            "uuid": "11111111-1111-1111-1111-111111111111",
        },
    )
    assert created.status_code == 201
    assert created.json()["online_status"] == "online"


def test_batch_delete_nodes(client: TestClient, admin_headers: dict[str, str]) -> None:
    node_ids = []
    for index in range(2):
        response = client.post(
            "/api/v1/nodes",
            headers=admin_headers,
            json={
                "source_type": "external",
                "name": f"node-{index}",
                "address": f"node-{index}.example.com",
                "port": 443,
                "protocol": "vless",
                "uuid": f"11111111-1111-1111-1111-11111111111{index}",
            },
        )
        assert response.status_code == 201
        node_ids.append(response.json()["id"])

    missing_id = "00000000-0000-0000-0000-000000000000"
    deleted = client.request(
        "DELETE",
        "/api/v1/nodes/batch",
        headers=admin_headers,
        json={"ids": [*node_ids, node_ids[0], missing_id]},
    )
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": 2, "missing_ids": [missing_id]}

    remaining = client.get("/api/v1/nodes", headers=admin_headers)
    assert remaining.status_code == 200
    assert remaining.json() == {"items": [], "total": 0}

from contextlib import nullcontext

import httpx

from thesistrace.entrypoints import cloud_node


def test_node_health_requires_a_successful_gateway_poll(tmp_path, monkeypatch):
    marker = tmp_path / "heartbeat"
    marker.touch()
    monkeypatch.setenv("THESISTRACE_COMPUTE_HEARTBEAT", str(marker))
    monkeypatch.setenv("THESISTRACE_COMPUTE_TOKEN", "fixture")
    monkeypatch.setenv("THESISTRACE_INTERNAL_API_ORIGIN", "https://gateway.example.test")
    monkeypatch.setattr(cloud_node, "node_storage", lambda: nullcontext((None, "bucket", tmp_path)))
    reply_status = 403
    transport = httpx.MockTransport(lambda _: httpx.Response(reply_status))
    client_type = httpx.Client
    monkeypatch.setattr(
        cloud_node.httpx, "Client", lambda **opts: client_type(transport=transport, **opts)
    )

    with cloud_node.node_clients() as (gateway, *_):
        assert not marker.exists()
        gateway.post("/internal/compute/datasets/claim")
        assert not marker.exists()
        reply_status = 204
        gateway.post("/internal/compute/datasets/claim")
        assert marker.exists()
        marker.unlink()
        gateway.post("/internal/compute/experiments/E1/leases/L1/renew")
        assert marker.exists()

"""Flask drill page for VLAN re-homing on a small simulated L2 switch."""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from switch import DEFAULT_QUEUE_LIMIT, DrillError, Switch, parse_port, parse_vlan

DEFAULT_PORT_VLANS: dict[int, int] = {1: 10, 2: 10, 3: 10, 4: 20, 5: 20}
PRESET_VLANS: tuple[int, ...] = (10, 20)


def _load_port_vlans() -> dict[int, int]:
    """Allow overriding the preset topology, e.g. VLAN_DRILL_PORTS=1:10,2:10,3:20."""
    raw = os.environ.get("VLAN_DRILL_PORTS", "").strip()
    if not raw:
        return dict(DEFAULT_PORT_VLANS)
    layout: dict[int, int] = {}
    for item in raw.split(","):
        try:
            port_s, vlan_s = item.split(":", 1)
            port, vlan = parse_port(port_s), parse_vlan(vlan_s)
        except (ValueError, DrillError) as exc:
            raise SystemExit(f"VLAN_DRILL_PORTS 格式无效: {raw!r} ({exc})") from exc
        if port in layout:
            raise SystemExit(f"VLAN_DRILL_PORTS 中端口 {port} 重复")
        layout[port] = vlan
    if not layout:
        raise SystemExit("VLAN_DRILL_PORTS 不能为空")
    return layout


def _json_body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise DrillError("请求体必须是 JSON 对象")
    return data


def create_app(switch: Switch | None = None) -> Flask:
    app = Flask(__name__)
    app.json.ensure_ascii = False
    initial_layout = _load_port_vlans()
    sw = switch or Switch(initial_layout, queue_limit=DEFAULT_QUEUE_LIMIT)
    app.extensions["drill_switch"] = sw
    app.extensions["initial_layout"] = dict(initial_layout)

    def state_payload(extra: dict | None = None) -> dict:
        payload = sw.snapshot()
        payload["preset_vlans"] = list(PRESET_VLANS)
        payload["configured_vlans"] = sorted(
            set(PRESET_VLANS) | {port["vlan"] for port in payload["ports"]}
        )
        if extra:
            payload.update(extra)
        return payload

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            preset_vlans=list(PRESET_VLANS),
            queue_limit=sw.queue_limit,
            ports=sorted(sw.ports),
        )

    @app.get("/api/state")
    def api_state():
        return jsonify(state_payload())

    @app.post("/api/frames")
    def api_send():
        data = _json_body()
        result = sw.send(
            data.get("ingress"),
            data.get("src"),
            data.get("dst"),
            vlan=data.get("vlan"),
        )
        return jsonify(state_payload({"result": result}))

    @app.post("/api/ports/<int:port>/pause")
    def api_pause(port: int):
        data = _json_body()
        if "paused" not in data:
            raise DrillError("缺少 paused 字段")
        result = sw.set_paused(port, data["paused"])
        return jsonify(state_payload({"result": result}))

    @app.post("/api/ports/<int:port>/vlan")
    def api_set_vlan(port: int):
        data = _json_body()
        if "vlan" not in data:
            raise DrillError("缺少 vlan 字段")
        result = sw.set_vlan(port, data["vlan"])
        return jsonify(state_payload({"result": result}))

    @app.post("/api/reset")
    def api_reset():
        data = request.get_json(silent=True)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise DrillError("请求体必须是 JSON 对象")
        layout = data.get("ports") or app.extensions["initial_layout"]
        if not isinstance(layout, dict):
            raise DrillError("ports 必须是 {端口: VLAN} 对象")
        parsed_layout = {parse_port(port): parse_vlan(vlan) for port, vlan in layout.items()}
        return jsonify(state_payload({"result": sw.reset(parsed_layout)}))

    @app.get("/api/health")
    def api_health():
        return jsonify({"status": "ok"})

    @app.errorhandler(DrillError)
    def handle_drill_error(exc: DrillError):
        return jsonify({"error": str(exc)}), exc.status_code

    @app.errorhandler(404)
    def handle_404(_exc):
        if request.path.startswith("/api/"):
            return jsonify({"error": "接口不存在"}), 404
        return render_template("404.html"), 404

    @app.errorhandler(405)
    def handle_405(_exc):
        if request.path.startswith("/api/"):
            return jsonify({"error": "请求方法不允许"}), 405
        return render_template("404.html"), 405

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=False)

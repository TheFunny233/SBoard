from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from sboard.models import Group, Node, RuleSet, Subscription
from sboard.services.link_options import (
    REALITY_MLKEM_OPTION,
    REALITY_MLKEM_PARAM,
    clash_compatibility_issues,
    normalize_vless_reality_options,
    share_extra_params,
    ss_plugin_options,
)
from sboard.services.xhttp import clash_xhttp_options

GEOSITE_URL = "https://testingcf.jsdelivr.net/gh/MetaCubeX/meta-rules-dat@release/geosite.dat"


@dataclass(slots=True)
class GeneratedSubscription:
    content: str
    node_ids: list[str]
    warnings: list[str]

    @property
    def etag(self) -> str:
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest()


def selected_nodes(db: Session, subscription: Subscription) -> list[Node]:
    if subscription.include_all_nodes:
        return list(
            db.scalars(
                select(Node)
                .where(Node.enabled.is_(True))
                .order_by(Node.sort_order, Node.name, Node.id)
            ).all()
        )

    by_id: dict[str, Node] = {}
    for node in subscription.nodes:
        by_id[node.id] = node
    for group in subscription.groups:
        for node in group.nodes:
            by_id[node.id] = node
    for tag in subscription.tags:
        for node in tag.nodes:
            by_id[node.id] = node
    return sorted(
        (node for node in by_id.values() if node.enabled),
        key=lambda node: (node.sort_order, node.name, node.id),
    )


def _unique_names(nodes: list[Node], reserved: set[str] | None = None) -> dict[str, str]:
    used = set(reserved or ())
    names: dict[str, str] = {}
    for node in nodes:
        base = node.name.strip() or f"{node.protocol}-{node.address}:{node.port}"
        names[node.id] = _unique_proxy_group_name(base, used)
    return names


def _compact(mapping: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in mapping.items() if value is not None}


def _apply_transport(proxy: dict[str, Any], node: Node, extra: dict[str, Any]) -> None:
    network = {"raw": "tcp", "websocket": "ws"}.get(node.network, node.network)
    if network in {None, "tcp"} and extra.get("header_type") == "http":
        network = "http"
    if network in {None, "tcp"}:
        return
    proxy["network"] = network
    if network == "xhttp":
        proxy["xhttp-opts"] = clash_xhttp_options(node.path, node.host, extra)
    elif network in {"ws", "httpupgrade"}:
        ws: dict[str, Any] = {}
        if node.path:
            ws["path"] = node.path
        if node.host:
            ws["headers"] = {"Host": node.host}
        if network == "httpupgrade":
            proxy["network"] = "ws"
            ws["v2ray-http-upgrade"] = True
        if ws:
            proxy["ws-opts"] = ws
    elif network == "grpc" and (node.service_name or node.path):
        proxy["grpc-opts"] = {"grpc-service-name": node.service_name or node.path}
    elif network == "http":
        proxy["http-opts"] = {
            "path": [node.path or "/"],
            **({"headers": {"Host": node.host.split(",")}} if node.host else {}),
        }
    elif network == "h2":
        proxy["h2-opts"] = {
            "path": node.path or "/",
            **({"host": node.host.split(",")} if node.host else {}),
        }


def _apply_tls_options(proxy: dict[str, Any], node: Node, extra: dict[str, Any]) -> None:
    for source, target in {
        "allow_insecure": "skip-cert-verify",
        "alpn": "alpn",
        "verify_cert_name": "name-cert-verify",
    }.items():
        if source in extra:
            proxy[target] = extra[source]
    if pins := extra.get("certificate_pins"):
        proxy["fingerprint"] = pins[0]
    if ech := extra.get("ech"):
        proxy["ech-opts"] = {"enable": True, "config": ech}
    if node.protocol in {"vless", "vmess", "trojan"}:
        if extra.get("client_fingerprint"):
            proxy["client-fingerprint"] = extra["client_fingerprint"]
        # Legacy imports used reality=True even on non-REALITY protocols.
        if node.reality and (node.protocol == "vless" or node.public_key):
            proxy.setdefault("client-fingerprint", "chrome")
            proxy["reality-opts"] = _compact(
                {
                    "public-key": node.public_key,
                    "short-id": node.short_id,
                    "spider-x": extra.get("spider_x"),
                    REALITY_MLKEM_PARAM: extra.get(REALITY_MLKEM_OPTION, True),
                }
            )


def _clash_proxy(node: Node, name: str) -> dict[str, Any] | None:
    extra = node.extra_json or {}
    if clash_compatibility_issues(node.protocol, node.network, extra, node.security):
        return None
    common = {"name": name, "server": node.address, "port": node.port}

    if node.protocol == "vless":
        if node.security == "reality":
            extra = normalize_vless_reality_options(extra)
        proxy = _compact(
            {
                **common,
                "type": "vless",
                "uuid": node.uuid,
                "udp": True,
                "tls": node.tls,
                "servername": node.sni,
                "flow": node.flow,
                "encryption": extra.get("encryption"),
                "client-fingerprint": extra.get("client_fingerprint", "chrome")
                if node.reality
                else extra.get("client_fingerprint"),
            }
        )
        _apply_tls_options(proxy, node, extra)
        _apply_transport(proxy, node, extra)
        return proxy

    if node.protocol == "vmess":
        proxy = _compact(
            {
                **common,
                "type": "vmess",
                "uuid": node.uuid,
                "alterId": int(extra.get("alter_id", 0)),
                "cipher": extra.get("cipher", "auto"),
                "udp": True,
                "tls": node.tls,
                "servername": node.sni,
            }
        )
        _apply_tls_options(proxy, node, extra)
        _apply_transport(proxy, node, extra)
        return proxy

    if node.protocol == "trojan":
        proxy = _compact(
            {
                **common,
                "type": "trojan",
                "password": node.password,
                "udp": True,
                "sni": node.sni,
                "skip-cert-verify": bool(extra.get("allow_insecure", False)),
            }
        )
        _apply_tls_options(proxy, node, extra)
        _apply_transport(proxy, node, extra)
        return proxy

    if node.protocol in {"ss", "ss2022"}:
        return _compact(
            {
                **common,
                "type": "ss",
                "cipher": node.cipher,
                "password": node.password,
                "udp": True,
                **ss_plugin_options(extra),
            }
        )

    if node.protocol == "hysteria2":
        proxy = _compact(
            {
                **common,
                "type": "hysteria2",
                "password": node.password,
                "sni": node.sni,
                "skip-cert-verify": bool(extra.get("allow_insecure", False)),
                "obfs": extra.get("obfs"),
                "obfs-password": extra.get("obfs_password"),
                **{
                    target: extra[source]
                    for source, target in {
                        "ports": "ports",
                        "hop_interval": "hop-interval",
                        "up": "up",
                        "down": "down",
                        "obfs_min_packet_size": "obfs-min-packet-size",
                        "obfs_max_packet_size": "obfs-max-packet-size",
                    }.items()
                    if source in extra
                },
            }
        )
        _apply_tls_options(proxy, node, extra)
        return proxy

    if node.protocol == "tuic":
        proxy = _compact(
            {
                **common,
                "type": "tuic",
                "uuid": node.uuid,
                "password": node.password,
                "sni": node.sni,
                "udp-relay-mode": extra.get("udp_relay_mode", "native"),
                "congestion-controller": extra.get("congestion_controller", "bbr"),
                "skip-cert-verify": bool(extra.get("allow_insecure", False)),
                "disable-sni": extra.get("disable_sni"),
                "reduce-rtt": extra.get("reduce_rtt"),
            }
        )
        _apply_tls_options(proxy, node, extra)
        return proxy
    return None


def _rule_with_target(condition: str, target: str) -> str:
    parts = [part.strip() for part in condition.split(",")]
    if parts[-1].lower() == "no-resolve":
        return ",".join([*parts[:-1], target, parts[-1]])
    return ",".join([*parts, target])


def _unique_proxy_group_name(base: str, used_names: set[str]) -> str:
    name = base.strip() or "Route"
    candidate = name
    suffix = 2
    while candidate in used_names:
        candidate = f"{name} ({suffix})"
        suffix += 1
    used_names.add(candidate)
    return candidate


def _managed_rules(
    db: Session,
    included_node_ids: set[str],
    names: dict[str, str],
    used_names: set[str],
    main_group_name: str,
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    rule_sets = db.scalars(
        select(RuleSet)
        .options(
            selectinload(RuleSet.target_node),
            selectinload(RuleSet.target_group).selectinload(Group.nodes),
        )
        .where(RuleSet.enabled.is_(True))
        .order_by(RuleSet.sort_order, RuleSet.name, RuleSet.id)
    ).all()
    rules: list[str] = []
    warnings: list[str] = []
    routing_groups: list[dict[str, Any]] = []
    group_targets: dict[str, str] = {}
    for rule_set in rule_sets:
        if rule_set.target_mode == "direct":
            target = "DIRECT"
        elif rule_set.target_mode == "reject":
            target = "REJECT"
        elif rule_set.target_mode == "proxy":
            target = main_group_name
        elif rule_set.target_mode == "group":
            if rule_set.target_group is None:
                warnings.append(
                    f"Rule set {rule_set.name} skipped because its target group no longer exists"
                )
                continue
            target = group_targets.get(rule_set.target_group.id, "")
            if not target:
                member_names = [
                    names[node.id]
                    for node in sorted(
                        rule_set.target_group.nodes,
                        key=lambda node: (node.sort_order, node.name, node.id),
                    )
                    if node.id in included_node_ids
                ]
                if not member_names:
                    warnings.append(
                        f"Rule set {rule_set.name} skipped because target group "
                        f"{rule_set.target_group.name} has no nodes in this subscription"
                    )
                    continue
                target = _unique_proxy_group_name(rule_set.target_group.name, used_names)
                group_targets[rule_set.target_group.id] = target
                group = rule_set.target_group
                policy: dict[str, Any] = {
                    "name": target,
                    "type": group.strategy,
                    "proxies": member_names,
                }
                if group.strategy in {"url-test", "fallback"}:
                    policy.update(url=group.test_url, interval=group.test_interval, lazy=False)
                if group.strategy == "url-test":
                    policy["tolerance"] = group.test_tolerance
                routing_groups.append(policy)
        elif rule_set.node_id and rule_set.node_id in included_node_ids:
            target = names[rule_set.node_id]
        else:
            warnings.append(
                f"Rule set {rule_set.name} skipped because its target node is not in this subscription"
            )
            continue
        rules.extend(
            _rule_with_target(condition, target) for condition in rule_set.rules_json or []
        )
    return rules, warnings, routing_groups


def generate_clash(db: Session, subscription: Subscription) -> GeneratedSubscription:
    nodes = selected_nodes(db, subscription)
    config = subscription.config_json or {}
    reserved = {"DIRECT", "REJECT"}
    group_name = _unique_proxy_group_name(str(config.get("group_name") or "Proxy"), reserved)
    auto_group_name = _unique_proxy_group_name(
        str(config.get("auto_group_name") or "Auto"), reserved
    )
    names = _unique_names(nodes, reserved)
    proxies: list[dict[str, Any]] = []
    included: list[str] = []
    warnings: list[str] = []
    main_members: list[str] = []
    auto_members: list[str] = []

    for node in nodes:
        issues = clash_compatibility_issues(
            node.protocol, node.network, node.extra_json or {}, node.security
        )
        if issues:
            warnings.extend(f"节点 {node.name} 已从 Clash 订阅排除：{issue}" for issue in issues)
            continue
        proxy = _clash_proxy(node, names[node.id])
        if proxy is None:
            warnings.append(
                f"Node {node.name} ({node.id}) uses unsupported protocol {node.protocol}"
            )
            continue
        proxies.append(proxy)
        included.append(node.id)
        if node.include_in_main_group:
            main_members.append(names[node.id])
        if node.include_in_auto_group:
            auto_members.append(names[node.id])

    test_url = str(config.get("test_url") or "https://www.gstatic.com/generate_204")
    interval = int(config.get("test_interval") or 300)
    include_auto = bool(config.get("include_auto", True)) and bool(auto_members)

    choices = ([auto_group_name] if include_auto else []) + main_members + ["DIRECT"]
    proxy_groups: list[dict[str, Any]] = [
        {"name": group_name, "type": "select", "proxies": choices}
    ]
    if include_auto:
        proxy_groups.append(
            {
                "name": auto_group_name,
                "type": "url-test",
                "proxies": auto_members,
                "url": test_url,
                "interval": interval,
            }
        )

    used_names = {names[node_id] for node_id in included} | {
        group_name, auto_group_name, "DIRECT", "REJECT"
    }
    managed_rules, rule_warnings, routing_groups = _managed_rules(
        db, set(included), names, used_names, group_name
    )
    proxy_groups.extend(routing_groups)
    warnings.extend(rule_warnings)
    raw_rules = config.get("rules")
    subscription_rules = raw_rules if isinstance(raw_rules, list) and raw_rules else []
    rules = [*managed_rules, *subscription_rules]
    if not any(rule.strip().upper().startswith("MATCH,") for rule in rules):
        rules.append(f"MATCH,{group_name}")
    document = {
        "unified-delay": True,
        "proxies": proxies,
        "proxy-groups": proxy_groups,
        "rules": rules,
    }
    if any(rule.strip().upper().startswith("GEOSITE,") for rule in rules):
        # category-* sets are absent from many lite databases. Use the full dataset.
        document.update(
            {
                "geox-url": {"geosite": GEOSITE_URL},
                "geo-auto-update": True,
                "geo-update-interval": 24,
            }
        )
    content = yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=4096)
    if warnings:
        # Public subscriptions also expose compatibility warnings, as YAML comments.
        comments = "\n".join(f"# {line}" for warning in warnings for line in warning.splitlines())
        content = comments + "\n" + content
    return GeneratedSubscription(content=content, node_ids=included, warnings=warnings)


def _b64_url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _endpoint_host(address: str) -> str:
    return f"[{address}]" if ":" in address and not address.startswith("[") else address


def _share_security(node: Node) -> str:
    if node.security not in {None, "", "none", "tls", "reality"}:
        return node.security
    reality = node.reality and (node.protocol == "vless" or node.public_key)
    return "reality" if reality else ("tls" if node.tls else "none")


def _tls_share_params(node: Node) -> dict[str, Any]:
    extra = node.extra_json or {}
    params = share_extra_params(extra)
    if (
        REALITY_MLKEM_OPTION in extra
        and node.protocol == "vless"
        and _share_security(node) == "reality"
    ):
        params[REALITY_MLKEM_PARAM] = str(extra[REALITY_MLKEM_OPTION]).lower()
    params.update(
        _compact(
            {
                "fp": extra.get("client_fingerprint"),
                "alpn": ",".join(extra["alpn"]) if extra.get("alpn") else None,
                "allowInsecure": "1" if extra.get("allow_insecure") else None,
                "ech": extra.get("ech"),
                "vcn": extra.get("verify_cert_name"),
                "pcs": ",".join(
                    base64.b64encode(bytes.fromhex(pin)).decode("ascii")
                    for pin in extra["certificate_pins"]
                )
                if extra.get("certificate_pins")
                else None,
            }
        )
    )
    if node.network == "xhttp":
        if extra.get("xhttp_mode") is not None:
            params["mode"] = extra["xhttp_mode"]
        if extra.get("xhttp_extra") is not None:
            params["extra"] = json.dumps(
                extra["xhttp_extra"], ensure_ascii=False, separators=(",", ":")
            )
    return params


def share_link(node: Node, name: str) -> str | None:
    host = _endpoint_host(node.address)
    fragment = quote(name, safe="")
    extra = node.extra_json or {}

    if node.protocol == "vless" and node.uuid:
        query = _compact(
            {
                **_tls_share_params(node),
                "type": node.network or "tcp",
                "encryption": extra.get("encryption", "none"),
                "security": _share_security(node),
                "sni": node.sni,
                "pbk": node.public_key if node.reality else None,
                "sid": node.short_id if node.reality else None,
                "spx": extra.get("spider_x") if node.reality else None,
                "flow": node.flow,
                "path": node.path,
                "host": node.host,
                "serviceName": node.service_name,
                "headerType": extra.get("header_type"),
            }
        )
        return f"vless://{quote(node.uuid, safe='')}@{host}:{node.port}?{urlencode(query, doseq=True)}#{fragment}"

    if node.protocol == "vmess" and node.uuid:
        payload = {
            **extra.get("vmess_fields", {}),
            **_tls_share_params(node),
            "v": "2",
            "ps": name,
            "add": node.address,
            "port": str(node.port),
            "id": node.uuid,
            "aid": str(extra.get("alter_id", 0)),
            "scy": str(extra.get("cipher", "auto")),
            "net": node.network or "tcp",
            "type": extra.get("header_type", "none"),
            "host": node.host or "",
            "path": node.service_name if node.network == "grpc" else (node.path or ""),
            "tls": "tls" if node.tls else "",
            "sni": node.sni or "",
        }
        encoded = base64.b64encode(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        return f"vmess://{encoded}"

    if node.protocol == "trojan" and node.password:
        query = _compact(
            {
                **_tls_share_params(node),
                "security": _share_security(node),
                "pbk": node.public_key if node.reality else None,
                "sid": node.short_id if node.reality else None,
                "spx": extra.get("spider_x") if node.reality else None,
                "sni": node.sni,
                "type": node.network or "tcp",
                "path": node.path,
                "host": node.host,
                "serviceName": node.service_name,
                "allowInsecure": "1" if extra.get("allow_insecure") else None,
            }
        )
        return f"trojan://{quote(node.password, safe='')}@{host}:{node.port}?{urlencode(query, doseq=True)}#{fragment}"

    if node.protocol in {"ss", "ss2022"} and node.cipher and node.password:
        credentials = _b64_url(f"{node.cipher}:{node.password}".encode())
        query_string = extra.get("plugin_query")
        query_suffix = f"?{query_string}" if query_string else ""
        return f"ss://{credentials}@{host}:{node.port}{query_suffix}#{fragment}"

    if node.protocol == "hysteria2" and node.password:
        query = _compact(
            {
                **_tls_share_params(node),
                "sni": node.sni,
                "insecure": "1" if extra.get("allow_insecure") else None,
                "obfs": extra.get("obfs"),
                "obfs-password": extra.get("obfs_password"),
                "pinSHA256": ",".join(extra["certificate_pins"])
                if extra.get("certificate_pins")
                else None,
                "hopInterval": extra.get("hop_interval"),
                "up": extra.get("up"),
                "down": extra.get("down"),
                "minPacketSize": extra.get("obfs_min_packet_size"),
                "maxPacketSize": extra.get("obfs_max_packet_size"),
            }
        )
        query.pop("pcs", None)
        query.pop("allowInsecure", None)
        ports = extra.get("ports") or node.port
        return f"hysteria2://{quote(node.password, safe='')}@{host}:{ports}?{urlencode(query, doseq=True)}#{fragment}"

    if node.protocol == "tuic" and node.uuid and node.password:
        query = _compact(
            {
                **_tls_share_params(node),
                "sni": node.sni,
                "congestion_control": extra.get("congestion_controller"),
                "udp_relay_mode": extra.get("udp_relay_mode"),
                "allow_insecure": "1" if extra.get("allow_insecure") else None,
                "disable_sni": "1" if extra.get("disable_sni") else None,
                "reduce_rtt": "1" if extra.get("reduce_rtt") else None,
            }
        )
        return (
            f"tuic://{quote(node.uuid, safe='')}:{quote(node.password, safe='')}"
            f"@{host}:{node.port}?{urlencode(query, doseq=True)}#{fragment}"
        )
    return None


def generate_v2ray(db: Session, subscription: Subscription) -> GeneratedSubscription:
    nodes = selected_nodes(db, subscription)
    names = _unique_names(nodes)
    links: list[str] = []
    included: list[str] = []
    warnings: list[str] = []
    for node in nodes:
        link = share_link(node, names[node.id])
        if link is None:
            warnings.append(f"Node {node.name} ({node.id}) cannot be serialized as a share link")
            continue
        links.append(link)
        included.append(node.id)
    plain = "\n".join(links)
    content = base64.b64encode(plain.encode("utf-8")).decode("ascii")
    return GeneratedSubscription(content=content, node_ids=included, warnings=warnings)

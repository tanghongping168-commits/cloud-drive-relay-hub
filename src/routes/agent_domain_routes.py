"""Authenticated domain self-service; network operations run in the worker."""
from flask import Blueprint, current_app, g
import sqlite3

from src.routes.agent_routes import json_fields, limited, success
from src.services.agent_auth_service import agent_required
from src.services import domain_lifecycle_service as domains

domain_bp = Blueprint("agent_domains", __name__)


@domain_bp.errorhandler(sqlite3.Error)
def database_error(exc):
    from src.routes.agent_routes import agent_database_error
    return agent_database_error(exc)


@domain_bp.before_request
def control_host():
    from src.routes.agent_routes import only_control_host
    return only_control_host()


@domain_bp.get("/agent-api/v1/domains")
@agent_required
def domain_list():
    ready = True
    try:
        policy = domains.DomainPolicy.configured(current_app.config)
    except domains.DistributionError:
        ready, policy = False, None
    return success({"items": domains.list_domains(g.agent_identity["tenant_id"], g.agent_identity["id"],
        current_app.config["DISTRIBUTION_SECRET"]), "ingress_ready": ready,
        "ingress_ips": list(policy.ingress_ips) if policy else []})


@domain_bp.post("/agent-api/v1/domains")
@agent_required
def domain_add():
    limited("domain-add", 20, 3600)
    data = json_fields({"hostname"})
    return success(domains.add_domain(g.agent_identity["tenant_id"], g.agent_identity["id"], data["hostname"],
        current_app.config["DISTRIBUTION_SECRET"], domains.DomainPolicy.configured(current_app.config)), 201)


@domain_bp.post("/agent-api/v1/domains/<int:domain_id>/verify")
@agent_required
def domain_verify(domain_id):
    json_fields(set())
    limited("domain-verify", 30, 300)
    domains.DomainPolicy.configured(current_app.config)
    return success(domains.schedule_check(g.agent_identity["tenant_id"], g.agent_identity["id"], domain_id), 202)


@domain_bp.post("/agent-api/v1/domains/<int:domain_id>/challenge")
@agent_required
def domain_challenge(domain_id):
    json_fields(set())
    limited("domain-challenge", 10, 300)
    return success(domains.reset_challenge(g.agent_identity["tenant_id"], g.agent_identity["id"], domain_id,
        current_app.config["DISTRIBUTION_SECRET"]))


@domain_bp.delete("/agent-api/v1/domains/<int:domain_id>")
@agent_required
def domain_detach(domain_id):
    json_fields(set())
    domains.detach_domain(g.agent_identity["tenant_id"], g.agent_identity["id"], domain_id)
    return success({})

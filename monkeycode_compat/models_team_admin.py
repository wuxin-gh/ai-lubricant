"""Tortoise models for the MonkeyCode team-administration domain (``mc_*`` only).

These back the team management surface (``/api/v1/teams/*``): team-scoped models,
OIDC config, audit log, and the group link tables that hosts/images/models use to
scope resources to team groups. All additive ``mc_*`` tables — they never shadow
the main service's ``provider_*`` / ``model_*`` / ``users`` tables.

Team models here are the platform's own LLM channel records for the team surface;
they are independent of the main service's provider/model catalog and exist only
so the team console can manage its own model list.
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class TeamModel(Model):
    """A team-scoped LLM channel config (independent of main provider_*/model_*).

    ``api_key`` is a secret and must be masked before leaving the service.
    ``last_check_*`` are written by the health-check endpoints.
    """

    id = fields.UUIDField(pk=True)
    team_id = fields.UUIDField()
    provider = fields.CharField(max_length=64)
    model = fields.CharField(max_length=255)
    base_url = fields.CharField(max_length=512)
    api_key = fields.CharField(max_length=1024, null=True)
    interface_type = fields.CharField(max_length=32, default="openai_chat")
    temperature = fields.FloatField(null=True)
    support_image = fields.BooleanField(default=False)
    remark = fields.CharField(max_length=255, null=True)
    is_hidden = fields.BooleanField(default=False)
    last_check_at = fields.DatetimeField(null=True)
    last_check_success = fields.BooleanField(null=True)
    last_check_error = fields.CharField(max_length=1024, null=True)
    is_deleted = fields.BooleanField(default=False)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_team_models"
        indexes = (("team_id",),)


class TeamOIDCConfig(Model):
    """Team-scoped OIDC login configuration. ``client_secret`` is a secret."""

    id = fields.UUIDField(pk=True)
    team_id = fields.UUIDField()
    issuer = fields.CharField(max_length=512, null=True)
    client_id = fields.CharField(max_length=255, null=True)
    client_secret = fields.CharField(max_length=1024, null=True)
    display_name = fields.CharField(max_length=255, null=True)
    scopes = fields.CharField(max_length=512, null=True)
    email_domain = fields.CharField(max_length=255, null=True)
    enabled = fields.BooleanField(default=False)
    allow_password_login = fields.BooleanField(default=True)
    auto_create_member = fields.BooleanField(default=False)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_team_oidc_configs"
        indexes = (("team_id",),)


class Audit(Model):
    """Team audit log entry (cursor-paginated)."""

    id = fields.UUIDField(pk=True)
    team_id = fields.UUIDField()
    user_id = fields.UUIDField(null=True)
    operation = fields.CharField(max_length=255, null=True)
    request = fields.TextField(null=True)
    response = fields.TextField(null=True)
    source_ip = fields.CharField(max_length=64, null=True)
    user_agent = fields.CharField(max_length=512, null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_audits"
        indexes = (("team_id",), ("created_at",))


# ── Resource ↔ group link tables ────────────────────────────────────────────
# Hosts / images / models are scoped to team groups via these additive link
# tables (the MonkeyCode ent schema uses M2M edges; we model them explicitly).


class HostGroup(Model):
    host_id = fields.CharField(max_length=64)
    group_id = fields.UUIDField()

    class Meta:
        table = "mc_host_groups"
        unique_together = (("host_id", "group_id"),)
        indexes = (("host_id",), ("group_id",))


class ImageGroup(Model):
    image_id = fields.UUIDField()
    group_id = fields.UUIDField()

    class Meta:
        table = "mc_image_groups"
        unique_together = (("image_id", "group_id"),)
        indexes = (("image_id",), ("group_id",))


class TeamModelGroup(Model):
    model_id = fields.UUIDField()
    group_id = fields.UUIDField()

    class Meta:
        table = "mc_team_model_groups"
        unique_together = (("model_id", "group_id"),)
        indexes = (("model_id",), ("group_id",))

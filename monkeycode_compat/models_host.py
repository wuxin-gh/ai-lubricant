"""Tortoise models for the host domain (``mc_*`` tables only).

Mirror the MonkeyCode ent schema for hosts, virtual machines and images.
Storage only; multi-user isolation is enforced by ``user_id`` in the service
layer. VM lifecycle itself is owned by the external agent-compose runtime — this
domain is read-only from our side (list/info); create/terminal/port operations
depend on that runtime and are not implemented here.

Note: Host and VirtualMachine use string ids (matching MonkeyCode's ent schema
``field.String("id")``), not UUIDs. Image uses a UUID id.
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class Host(Model):
    """An execution node (host) owned by a platform user. Read-only here."""

    id = fields.CharField(max_length=64, pk=True)
    user_id = fields.UUIDField()
    hostname = fields.CharField(max_length=255, null=True)
    arch = fields.CharField(max_length=32, null=True)
    cores = fields.IntField(null=True)
    weight = fields.IntField(default=1)
    memory = fields.BigIntField(null=True)
    disk = fields.BigIntField(null=True)
    os = fields.CharField(max_length=64, null=True)
    external_ip = fields.CharField(max_length=64, null=True)
    internal_ip = fields.CharField(max_length=64, null=True)
    version = fields.CharField(max_length=64, null=True)
    machine_id = fields.CharField(max_length=255, null=True)
    remark = fields.CharField(max_length=255, null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_hosts"
        indexes = (("user_id",),)


class VirtualMachine(Model):
    """A VM record; lifecycle owned by agent-compose. Read-only here.

    ``access_token`` is a secret and must be masked before leaving the service.
    """

    id = fields.CharField(max_length=64, pk=True)
    access_token = fields.CharField(max_length=1024, null=True)
    host_id = fields.CharField(max_length=64)
    user_id = fields.UUIDField(null=True)
    model_id = fields.UUIDField(null=True)
    environment_id = fields.CharField(max_length=255, null=True)
    name = fields.CharField(max_length=255)
    hostname = fields.CharField(max_length=255, null=True)
    arch = fields.CharField(max_length=32, null=True)
    cores = fields.IntField(null=True)
    memory = fields.BigIntField(null=True)
    os = fields.CharField(max_length=64, null=True)
    external_ip = fields.CharField(max_length=64, null=True)
    internal_ip = fields.CharField(max_length=64, null=True)
    version = fields.CharField(max_length=64, null=True)
    machine_id = fields.CharField(max_length=255, null=True)
    repo_url = fields.CharField(max_length=512, null=True)
    repo_filename = fields.CharField(max_length=512, null=True)
    branch = fields.CharField(max_length=255, null=True)
    git_identity_id = fields.UUIDField(null=True)
    is_recycled = fields.BooleanField(null=True)
    conditions = fields.JSONField(null=True)
    expired_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_virtual_machines"
        indexes = (("host_id",), ("user_id",))


class Image(Model):
    """An execution-environment image owned by a platform user."""

    id = fields.UUIDField(pk=True)
    user_id = fields.UUIDField()
    name = fields.CharField(max_length=255)
    remark = fields.CharField(max_length=255, null=True)
    extension_package_id = fields.CharField(max_length=255, null=True)
    extension_image_id = fields.CharField(max_length=255, null=True)
    extension_version = fields.CharField(max_length=64, null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_images"
        indexes = (("user_id",),)

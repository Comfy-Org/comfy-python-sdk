"""``client.projects`` — Comfy Cloud Projects (preview).

Preview: available to workspaces with Projects enabled. Elsewhere every call
raises :class:`~comfy_sdk.exceptions.Forbidden` with ``code ==
"projects_not_available"``.

The models below type only the fields the SDK relies on and keep everything
else the server sends (``model_extra``), so a field added server-side is not
dropped. Roles are plain strings (``"viewer"``, ``"editor"``,
``"project_admin"``), not a closed set.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from comfy_low.transport import AsyncComfyLow, ComfyLow

from .exceptions import translating


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")


class Project(_Open):
    """A project. Fields beyond these are kept on ``model_extra``."""

    id: str
    name: str
    description: str | None = None


class ProjectMember(_Open):
    """A project member and their role."""

    user_id: str
    role: str


class ProjectQuota(_Open):
    """How many active projects the workspace may have, and whether it can create another."""

    max_active: int | None = None
    active: int | None = None
    can_create: bool | None = None


class ProjectList(_Open):
    """``projects.list()``: the projects, plus the workspace's project quota."""

    projects: list[Project] = []
    quota: ProjectQuota | None = None


class ProjectMemberList(_Open):
    """``projects.list_members()``: the project's members."""

    members: list[ProjectMember] = []


class Projects:
    """``client.projects`` — sync. Preview: available to workspaces with Projects enabled."""

    def __init__(self, low: ComfyLow) -> None:
        self._low = low

    def list(self) -> ProjectList:
        """The projects this caller can see, and the workspace's project quota."""
        with translating():
            data = self._low.list_projects()
        return ProjectList.model_validate(data)

    def create(self, name: str, *, description: str | None = None) -> Project:
        """Create a project named ``name``."""
        with translating():
            data = self._low.create_project(name, description=description)
        return Project.model_validate(data)

    def get(self, project_id: str) -> Project:
        """One project by id. A missing or invisible project raises ``NotFound``."""
        with translating():
            data = self._low.get_project(project_id)
        return Project.model_validate(data)

    def list_members(self, project_id: str) -> ProjectMemberList:
        """The members of ``project_id``."""
        with translating():
            data = self._low.list_project_members(project_id)
        return ProjectMemberList.model_validate(data)

    def set_member(self, project_id: str, user_id: str, role: str) -> ProjectMember:
        """Add ``user_id`` to ``project_id`` with ``role``, or change their role."""
        with translating():
            data = self._low.put_project_member(project_id, user_id, role)
        return ProjectMember.model_validate(data)

    def remove_member(self, project_id: str, user_id: str) -> None:
        """Remove ``user_id`` from ``project_id``."""
        with translating():
            self._low.delete_project_member(project_id, user_id)


class AsyncProjects:
    """``client.projects`` — async mirror of :class:`Projects`. Preview."""

    def __init__(self, low: AsyncComfyLow) -> None:
        self._low = low

    async def list(self) -> ProjectList:
        with translating():
            data = await self._low.list_projects()
        return ProjectList.model_validate(data)

    async def create(self, name: str, *, description: str | None = None) -> Project:
        with translating():
            data = await self._low.create_project(name, description=description)
        return Project.model_validate(data)

    async def get(self, project_id: str) -> Project:
        with translating():
            data = await self._low.get_project(project_id)
        return Project.model_validate(data)

    async def list_members(self, project_id: str) -> ProjectMemberList:
        with translating():
            data = await self._low.list_project_members(project_id)
        return ProjectMemberList.model_validate(data)

    async def set_member(self, project_id: str, user_id: str, role: str) -> ProjectMember:
        with translating():
            data = await self._low.put_project_member(project_id, user_id, role)
        return ProjectMember.model_validate(data)

    async def remove_member(self, project_id: str, user_id: str) -> None:
        with translating():
            await self._low.delete_project_member(project_id, user_id)


__all__ = [
    "AsyncProjects",
    "Project",
    "ProjectList",
    "ProjectMember",
    "ProjectMemberList",
    "ProjectQuota",
    "Projects",
]

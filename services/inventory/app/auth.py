"""Who is signed in to Users and Devices (one service, two tools on the site).

The front door does the signing in (the portal: the company identity provider, or passwords) and
vouches for the person on every request, with their level on that tool; access.py checks that.

    view    see everything
    edit    import and tag users, sync devices now
    admin   also the Jamf and Intune connections (Devices admins; Settings → Connections)
"""
from contextvars import ContextVar
from dataclasses import dataclass

from fastapi import HTTPException, Request

from . import access

DEVICES = "devices"
USERS = "users"
USERS_CT = "users-ct"        # Users - CT: a second list of users, its own access
# Which list of users this request is for: set where the app is mounted (/users or /users-ct).
LIST: ContextVar[str] = ContextVar("users_list", default=USERS)
ORG = "org"                  # Org chart: its own access, read only
DEPARTMENTS = "departments"  # Departments: its own access, read only
ALL_USERS = "all-users"      # All Users: Users - FTE and Users - CT together, its own access, read only
RETIRE = "retire"            # Device retirement: view sees runs, edit runs them, admin also its connections
RANK = {"view": 1, "edit": 2, "admin": 3}


@dataclass
class User:
    email: str
    name: str
    level: str

    @property
    def can_edit(self) -> bool:
        return RANK.get(self.level, 0) >= 2


def check_settings() -> None:
    access.check_settings()


def current_user(request: Request, tool: str) -> User | None:
    who = access.identity(request, tool)
    if not who:
        return None
    return User(who["email"], who["name"], who.get("level") or ("admin" if who.get("admin") else "edit"))


def _require(request: Request, tool: str, need: str = "view") -> User:
    user = current_user(request, tool)
    if not user:
        raise HTTPException(401, access.sign_in_message())
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "nscale-admin":
        raise HTTPException(403, "Missing request header.")   # only our own pages send it (no CORS)
    if RANK.get(user.level, 0) < RANK[need]:
        admins = "Device retirement" if tool == RETIRE else "Devices"
        raise HTTPException(403, f"Only {admins} admins can change the connections." if need == "admin"
                            else "You can view this but not change it. Ask for edit access.")
    return user


def devices_viewer(request: Request) -> User:
    return _require(request, DEVICES)


def devices_editor(request: Request) -> User:
    return _require(request, DEVICES, "edit")


def devices_admin(request: Request) -> User:
    return _require(request, DEVICES, "admin")


def users_viewer(request: Request) -> User:
    return _require(request, LIST.get())


def users_editor(request: Request) -> User:
    return _require(request, LIST.get(), "edit")


def org_viewer(request: Request) -> User:
    return _require(request, ORG)


def departments_viewer(request: Request) -> User:
    return _require(request, DEPARTMENTS)


def all_users_viewer(request: Request) -> User:
    return _require(request, ALL_USERS)


def all_users_editor(request: Request) -> User:
    return _require(request, ALL_USERS, "edit")


def retire_viewer(request: Request) -> User:
    return _require(request, RETIRE)


def retire_editor(request: Request) -> User:
    return _require(request, RETIRE, "edit")


def retire_admin(request: Request) -> User:
    return _require(request, RETIRE, "admin")
